import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { QcHomePeriodStatsPayload, QcHomePeriodType } from '../types'

const routeState = reactive<{ fullPath: string; query: Record<string, string> }>({
  fullPath: '/workstation-v5/qc-overview',
  query: {},
})

const authState = reactive<{
  user: { id: string; roles: string[]; is_demo_account: boolean }
  userRoles: string[]
}>({
  user: { id: 'u-admin', roles: ['admin'], is_demo_account: false },
  userRoles: ['admin'],
})

const routerPush = vi.fn()
const routerReplace = vi.fn()

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
  useRouter: () => ({
    push: routerPush,
    replace: routerReplace,
  }),
}))

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => authState,
}))

const apiGetMock = vi.fn()
vi.mock('@/services/apiService', () => ({
  ApiService: {
    get: (...args: unknown[]) => apiGetMock(...args),
  },
}))

import QCOverviewView from '../QCOverviewView.vue'

function makeHomePayload(
  recordsTotal = 18,
  options?: { departmentOptions?: string[]; department?: string | null },
) {
  const scope = {
    hospital_scope: 'all',
    department: options?.department ?? null,
    scene: 'final',
    rule_set_key: 'luxian_0609_qc_v1',
    rule_set_version: 'v1',
    generated_at: '2026-11-24T04:00:00Z',
  }
  return {
    success: true,
    data: {
      department_options: options?.departmentOptions ?? ['心内科', '呼吸内科'],
      scope,
      clinical_qc: {
        scope,
        kpis: {
          records_total: recordsTotal,
          qc_pending_total: 0,
          qc_completed_total: recordsTotal,
          high_risk_review_total: 4,
          qc_partial_failed_total: 1,
          qc_failed_total: 0,
        },
        canonical_status_counts: {},
        department_distribution: [],
        physician_distribution: [],
        priority_items: [],
        rule_family_distribution: [],
        trend: null,
        comparison: null,
        data_health: {
          source_sync_status: 'healthy',
          source_error_total: 0,
          running_task_total: 0,
          running_task_state: 'idle',
          technical_error_total: 0,
          last_successful_qc_at: '2026-11-24T03:50:00Z',
        },
      },
    },
  }
}

function makePeriodPayload(
  period: QcHomePeriodType = 'last_7d',
  overrides?: Partial<{
    department: string | null
    kpis: Partial<QcHomePeriodStatsPayload['kpis']>
    trend: QcHomePeriodStatsPayload['trend']
    department_distribution: QcHomePeriodStatsPayload['department_distribution']
  }>,
): { success: true; data: QcHomePeriodStatsPayload } {
  const isToday = period === 'today'
  const baseKpis: QcHomePeriodStatsPayload['kpis'] = {
    qc_record_total: isToday ? 4 : 12,
    qc_completed_total: isToday ? 3 : 10,
    completed_event_total: isToday ? 5 : 15,
    problem_record_total: isToday ? 2 : 5,
    without_confirmed_problem_total: isToday ? 2 : 7,
    problem_rate: isToday ? 50.0 : 41.7,
    defect_total: isToday ? 6 : 19,
    average_defect_count: isToday ? 1.5 : 1.58,
    qc_partial_failed_total: isToday ? 1 : 2,
    ...overrides?.kpis,
  }
  const defaultTrend: QcHomePeriodStatsPayload['trend'] = isToday
    ? [
        { bucket: '00:00-04:00', label: '00-04', latest_record_total: 0, completed_event_total: 0, problem_record_total: 0, defect_total: 0, is_today: true, is_future: false },
        { bucket: '04:00-08:00', label: '04-08', latest_record_total: 1, completed_event_total: 1, problem_record_total: 0, defect_total: 0, is_today: true, is_future: false },
        { bucket: '08:00-12:00', label: '08-12', latest_record_total: 3, completed_event_total: 4, problem_record_total: 2, defect_total: 6, is_today: true, is_future: false },
        { bucket: '12:00-16:00', label: '12-16', latest_record_total: 0, completed_event_total: 0, problem_record_total: 0, defect_total: 0, is_today: true, is_future: true },
        { bucket: '16:00-20:00', label: '16-20', latest_record_total: 0, completed_event_total: 0, problem_record_total: 0, defect_total: 0, is_today: true, is_future: true },
        { bucket: '20:00-24:00', label: '20-24', latest_record_total: 0, completed_event_total: 0, problem_record_total: 0, defect_total: 0, is_today: true, is_future: true },
      ]
    : [
        { bucket: '2026-11-18', label: '11-18', latest_record_total: 1, completed_event_total: 1, problem_record_total: 0, defect_total: 0, is_today: false, is_future: false },
        { bucket: '2026-11-19', label: '11-19', latest_record_total: 2, completed_event_total: 3, problem_record_total: 1, defect_total: 4, is_today: false, is_future: false },
        { bucket: '2026-11-20', label: '11-20', latest_record_total: 0, completed_event_total: 0, problem_record_total: 0, defect_total: 0, is_today: false, is_future: false },
        { bucket: '2026-11-21', label: '11-21', latest_record_total: 2, completed_event_total: 2, problem_record_total: 1, defect_total: 3, is_today: false, is_future: false },
        { bucket: '2026-11-22', label: '11-22', latest_record_total: 2, completed_event_total: 2, problem_record_total: 1, defect_total: 3, is_today: false, is_future: false },
        { bucket: '2026-11-23', label: '11-23', latest_record_total: 1, completed_event_total: 2, problem_record_total: 0, defect_total: 3, is_today: false, is_future: false },
        { bucket: '2026-11-24', label: '11-24', latest_record_total: 4, completed_event_total: 5, problem_record_total: 2, defect_total: 6, is_today: true, is_future: false },
      ]

  const defaultDepts: QcHomePeriodStatsPayload['department_distribution'] = [
    {
      department: '心内科',
      record_total: 7,
      completed_record_total: 6,
      problem_record_total: 3,
      defect_total: 12,
      partial_failed_record_total: 1,
      average_defect_count: 1.71,
    },
    {
      department: '呼吸内科',
      record_total: 5,
      completed_record_total: 4,
      problem_record_total: 2,
      defect_total: 7,
      partial_failed_record_total: 1,
      average_defect_count: 1.4,
    },
  ]

  return {
    success: true,
    data: {
      scope: {
        period,
        timezone: 'Asia/Shanghai',
        time_basis: 'qc_completed_at',
        date_from: isToday ? '2026-11-24' : '2026-11-18',
        date_to: '2026-11-24',
        department: overrides?.department ?? null,
        hospital_scope: 'all',
        rule_set_key: 'luxian_0609_qc_v1',
        rule_set_version: 'v1',
        generated_at: '2026-11-24T04:00:00Z',
      },
      kpis: baseKpis,
      trend_granularity: isToday ? 'hour_4' : 'day',
      trend: overrides?.trend ?? defaultTrend,
      department_distribution: overrides?.department_distribution ?? defaultDepts,
    },
  }
}

function mountOverview() {
  return mount(QCOverviewView, {
    global: {
      stubs: {
        MqIcon: true,
        MqIconTile: true,
        'a-spin': { template: '<div><slot /></div>' },
        'a-alert': { template: '<div><slot /></div>' },
        'a-empty': { template: '<div><slot /></div>' },
        'a-select': {
          props: ['value'],
          emits: ['update:value'],
          template: '<select :value="value" @change="$emit(\'update:value\', $event.target.value)" />',
        },
        'a-select-option': { template: '<option><slot /></option>' },
        'a-input': {
          props: ['value'],
          emits: ['update:value'],
          template: '<input :value="value" @input="$emit(\'update:value\', $event.target.value)" />',
        },
      },
    },
  })
}

describe('QCOverviewView admin period stats integration', () => {
  beforeEach(() => {
    apiGetMock.mockReset()
    routerPush.mockReset()
    routerReplace.mockReset()
    routeState.fullPath = '/workstation-v5/qc-overview'
    routeState.query = {}
    authState.user = { id: 'u-admin', roles: ['admin'], is_demo_account: false }
    authState.userRoles = ['admin']
  })

  it('renders period stats only for analytics-authorized admin roles and never requests it for clinical roles', async () => {
    for (const allowedRole of ['admin', 'super_admin', 'qc_manager', 'sync_admin']) {
      apiGetMock.mockReset()
      authState.user = { id: `u-${allowedRole}`, roles: [allowedRole], is_demo_account: false }
      authState.userRoles = [allowedRole]
      apiGetMock.mockImplementation((url: string) => {
        if (url === '/api/v1/workstation/qc-home') return Promise.resolve(makeHomePayload())
        if (url === '/api/v1/workstation/qc-home/period-stats') return Promise.resolve(makePeriodPayload('last_7d'))
        throw new Error(`Unexpected URL: ${url}`)
      })

      const wrapper = mountOverview()
      await flushPromises()

      expect(wrapper.find('[data-testid="home-period-stats"]').exists()).toBe(true)
      const periodCalls = apiGetMock.mock.calls.filter(([url]) => url === '/api/v1/workstation/qc-home/period-stats')
      expect(periodCalls).toHaveLength(1)
      expect(periodCalls[0][1]).toEqual({ period: 'last_7d', department: undefined })
      wrapper.unmount()
    }

    for (const blockedRole of ['doctor', 'dept_qc']) {
      apiGetMock.mockReset()
      authState.user = { id: `u-${blockedRole}`, roles: [blockedRole], is_demo_account: false }
      authState.userRoles = [blockedRole]
      apiGetMock.mockResolvedValue(makeHomePayload())

      const wrapper = mountOverview()
      await flushPromises()

      expect(wrapper.find('[data-testid="home-period-stats"]').exists()).toBe(false)
      const periodCalls = apiGetMock.mock.calls.filter(([url]) => url === '/api/v1/workstation/qc-home/period-stats')
      expect(periodCalls).toHaveLength(0)
      wrapper.unmount()
    }
  })

  it('toggles today vs last_7d, renders KPI contracts, future placeholders, and empty-day 1-click switch', async () => {
    let todayEmpty = false
    apiGetMock.mockImplementation((url: string, params?: Record<string, unknown>) => {
      if (url === '/api/v1/workstation/qc-home') return Promise.resolve(makeHomePayload())
      if (url === '/api/v1/workstation/qc-home/period-stats') {
        const period = (params?.period as QcHomePeriodType) || 'last_7d'
        if (period === 'today' && todayEmpty) {
          return Promise.resolve(
            makePeriodPayload('today', {
              kpis: {
                qc_record_total: 0,
                completed_event_total: 0,
                problem_record_total: 0,
                without_confirmed_problem_total: 0,
                problem_rate: 0,
                defect_total: 0,
                average_defect_count: 0,
                qc_partial_failed_total: 0,
              },
              department_distribution: [],
            }),
          )
        }
        return Promise.resolve(makePeriodPayload(period))
      }
      throw new Error(`Unexpected URL: ${url}`)
    })

    const wrapper = mountOverview()
    await flushPromises()

    // Default last_7d KPIs: without_confirmed_problem_total has no percentage sign
    const withoutCard = wrapper.get('[data-testid="period-kpi-without-problem"]')
    expect(withoutCard.text()).toContain('无确定问题')
    expect(withoutCard.text()).toContain('7')
    expect(withoutCard.text()).not.toContain('%')
    expect(wrapper.get('[data-testid="period-kpi-records"]').text()).toContain('含重跑共 15 份次')
    expect(wrapper.get('[data-testid="period-kpi-records"]').text()).toContain('未全部完成 2 份')

    // Switch to today (with data): renders future slots as disabled with "未到"
    await wrapper.get('[data-testid="period-toggle-today"]').trigger('click')
    await flushPromises()

    const futureSlot = wrapper.get('[data-testid="period-trend-bucket-12:00-16:00"]')
    expect((futureSlot.element as HTMLButtonElement).disabled).toBe(true)
    expect(futureSlot.classes()).toContain('is-future')
    expect(futureSlot.text()).toContain('未到')

    // Switch back to last_7d, then to empty today to verify zero .is-zero + empty state 1-click return
    await wrapper.get('[data-testid="period-toggle-last7d"]').trigger('click')
    await flushPromises()
    todayEmpty = true
    await wrapper.get('[data-testid="period-toggle-today"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="period-kpi-records"]').classes()).toContain('is-zero')
    expect(wrapper.get('[data-testid="period-kpi-problems"]').classes()).toContain('is-zero')
    expect(wrapper.get('[data-testid="period-kpi-defects"]').classes()).toContain('is-zero')
    expect(wrapper.find('[data-testid="period-stats-empty"]').exists()).toBe(true)

    await wrapper.get('[data-testid="period-switch-to-7d"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="period-stats-empty"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="period-toggle-last7d"]').classes()).toContain('is-active')
    wrapper.unmount()
  })

  it('navigates to /workstation-v5/stats with completed_from, completed_to, and department query params', async () => {
    apiGetMock.mockImplementation((url: string, params?: Record<string, unknown>) => {
      if (url === '/api/v1/workstation/qc-home') {
        return Promise.resolve(makeHomePayload(18, { department: (params?.department as string) || null }))
      }
      if (url === '/api/v1/workstation/qc-home/period-stats') {
        return Promise.resolve(
          makePeriodPayload((params?.period as QcHomePeriodType) || 'last_7d', {
            department: (params?.department as string) || null,
          }),
        )
      }
      throw new Error(`Unexpected URL: ${url}`)
    })

    const wrapper = mountOverview()
    await flushPromises()

    await wrapper.get('select.qc-home-department').setValue('心内科')
    await flushPromises()

    await wrapper.get('[data-testid="period-open-analytics"]').trigger('click')
    expect(routerPush).toHaveBeenCalledWith({
      path: '/workstation-v5/stats',
      query: {
        completed_from: '2026-11-18T00:00:00+08:00',
        completed_to: '2026-11-24T23:59:59.999999+08:00',
        department: '心内科',
      },
    })
    wrapper.unmount()
  })

  it('disables full-analytics jump during initial load and while switching period or department until response matches', async () => {
    function deferred<T>() {
      let resolve!: (value: T) => void
      const promise = new Promise<T>((res) => {
        resolve = res
      })
      return { promise, resolve }
    }

    const reqInitial = deferred<ReturnType<typeof makePeriodPayload>>()
    const reqToday = deferred<ReturnType<typeof makePeriodPayload>>()
    const reqDept = deferred<ReturnType<typeof makePeriodPayload>>()
    let periodCallIndex = 0

    apiGetMock.mockImplementation((url: string, params?: Record<string, unknown>) => {
      if (url === '/api/v1/workstation/qc-home') {
        return Promise.resolve(makeHomePayload(18, { department: (params?.department as string) || null }))
      }
      if (url === '/api/v1/workstation/qc-home/period-stats') {
        periodCallIndex += 1
        if (periodCallIndex === 1) return reqInitial.promise
        if (periodCallIndex === 2) return reqToday.promise
        return reqDept.promise
      }
      throw new Error(`Unexpected URL: ${url}`)
    })

    const wrapper = mountOverview()
    await flushPromises()

    // 1. 首次加载未完成时按钮禁用，点击不会进入无日期筛选的分析页
    const analyticsBtn = wrapper.get('[data-testid="period-open-analytics"]')
    expect((analyticsBtn.element as HTMLButtonElement).disabled).toBe(true)
    await analyticsBtn.trigger('click')
    expect(routerPush).not.toHaveBeenCalled()

    reqInitial.resolve(makePeriodPayload('last_7d'))
    await flushPromises()
    expect((analyticsBtn.element as HTMLButtonElement).disabled).toBe(false)

    // 2. 从「近7天」切到「今日」后响应未返回前按钮禁用，点击不会带入旧的近7天日期
    await wrapper.get('[data-testid="period-toggle-today"]').trigger('click')
    expect((analyticsBtn.element as HTMLButtonElement).disabled).toBe(true)
    await analyticsBtn.trigger('click')
    expect(routerPush).not.toHaveBeenCalled()

    reqToday.resolve(makePeriodPayload('today'))
    await flushPromises()
    expect((analyticsBtn.element as HTMLButtonElement).disabled).toBe(false)
    await analyticsBtn.trigger('click')
    expect(routerPush).toHaveBeenLastCalledWith({
      path: '/workstation-v5/stats',
      query: {
        completed_from: '2026-11-24T00:00:00+08:00',
        completed_to: '2026-11-24T23:59:59.999999+08:00',
      },
    })

    // 3. 切换科室后响应未返回前按钮禁用，响应返回后携带最新科室与今日日期
    routerPush.mockClear()
    await wrapper.get('select.qc-home-department').setValue('心内科')
    expect((analyticsBtn.element as HTMLButtonElement).disabled).toBe(true)
    await analyticsBtn.trigger('click')
    expect(routerPush).not.toHaveBeenCalled()

    reqDept.resolve(makePeriodPayload('today', { department: '心内科' }))
    await flushPromises()
    expect((analyticsBtn.element as HTMLButtonElement).disabled).toBe(false)
    await analyticsBtn.trigger('click')
    expect(routerPush).toHaveBeenCalledWith({
      path: '/workstation-v5/stats',
      query: {
        completed_from: '2026-11-24T00:00:00+08:00',
        completed_to: '2026-11-24T23:59:59.999999+08:00',
        department: '心内科',
      },
    })
    wrapper.unmount()
  })

  it('syncs department one-way without watch loops, leaves dept distribution to full analytics, and isolates period errors', async () => {
    let failPeriod = false
    apiGetMock.mockImplementation((url: string, params?: Record<string, unknown>) => {
      if (url === '/api/v1/workstation/qc-home') {
        return Promise.resolve(makeHomePayload(18, { department: (params?.department as string) || null }))
      }
      if (url === '/api/v1/workstation/qc-home/period-stats') {
        if (failPeriod) return Promise.resolve({ success: false, error: 'period stats unavailable', data: null })
        return Promise.resolve(
          makePeriodPayload((params?.period as QcHomePeriodType) || 'last_7d', {
            department: (params?.department as string) || null,
          }),
        )
      }
      throw new Error(`Unexpected URL: ${url}`)
    })

    const wrapper = mountOverview()
    await flushPromises()

    const countPeriodCalls = () =>
      apiGetMock.mock.calls.filter(([url]) => url === '/api/v1/workstation/qc-home/period-stats').length
    expect(countPeriodCalls()).toBe(1)

    // Changing homepage department triggers exactly 1 period-stats request (no loop)
    await wrapper.get('select.qc-home-department').setValue('心内科')
    await flushPromises()
    expect(countPeriodCalls()).toBe(2)

    // 近期科室分布已收进完整分析页，首页卡片只保留指标与曲线
    expect(wrapper.find('[data-testid="period-dept-row"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="period-dept-block"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="period-trend-block"] svg path').exists()).toBe(true)

    // Period endpoint failure degrades only the period card, leaving homepage KPIs intact
    failPeriod = true
    await wrapper.get('[aria-label="刷新首页数据"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="home-overview"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="period-stats-error"]').exists()).toBe(true)

    // Retry recovers cleanly
    failPeriod = false
    await wrapper.get('[data-testid="period-stats-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="period-stats-error"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="period-stats-kpis"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('selects the latest bucket with completed records by default instead of an empty today', async () => {
    const sparseTrend: QcHomePeriodStatsPayload['trend'] = [
      { bucket: '2026-12-06', label: '12-06', latest_record_total: 0, completed_event_total: 0, problem_record_total: 0, defect_total: 0, is_today: false, is_future: false },
      { bucket: '2026-12-07', label: '12-07', latest_record_total: 5, completed_event_total: 5, problem_record_total: 5, defect_total: 14, is_today: false, is_future: false },
      { bucket: '2026-12-08', label: '12-08', latest_record_total: 0, completed_event_total: 0, problem_record_total: 0, defect_total: 0, is_today: false, is_future: false },
      { bucket: '2026-12-10', label: '12-10', latest_record_total: 0, completed_event_total: 0, problem_record_total: 0, defect_total: 0, is_today: true, is_future: false },
    ]
    apiGetMock.mockImplementation((url: string) => {
      if (url === '/api/v1/workstation/qc-home') return Promise.resolve(makeHomePayload())
      if (url === '/api/v1/workstation/qc-home/period-stats') {
        return Promise.resolve(makePeriodPayload('last_7d', { trend: sparseTrend }))
      }
      throw new Error(`Unexpected URL: ${url}`)
    })

    const wrapper = mountOverview()
    await flushPromises()

    expect(wrapper.get('[data-testid="period-trend-bucket-2026-12-07"]').classes()).toContain('is-selected')
    expect(wrapper.get('[data-testid="period-trend-bucket-2026-12-10"]').classes()).not.toContain('is-selected')
    const tip = wrapper.get('[data-testid="period-trend-detail"]').text()
    expect(tip).toContain('5')
    expect(tip).toContain('问题 5 份')
    expect(tip).toContain('缺陷 14 处')

    await wrapper.get('[data-testid="period-trend-bucket-2026-12-10"]').trigger('click')
    expect(wrapper.get('[data-testid="period-trend-bucket-2026-12-10"]').classes()).toContain('is-selected')
    expect(wrapper.get('[data-testid="period-trend-detail"]').text()).toContain('今日 2026-12-10')
    wrapper.unmount()
  })

  it('hides partial-failed note for demo admin accounts while keeping it for super_admin', async () => {
    authState.user = { id: 'u-demo', roles: ['admin'], is_demo_account: true }
    authState.userRoles = ['admin']
    apiGetMock.mockImplementation((url: string) => {
      if (url === '/api/v1/workstation/qc-home') return Promise.resolve(makeHomePayload())
      if (url === '/api/v1/workstation/qc-home/period-stats') return Promise.resolve(makePeriodPayload('last_7d'))
      throw new Error(`Unexpected URL: ${url}`)
    })

    const demoWrapper = mountOverview()
    await flushPromises()
    expect(demoWrapper.get('[data-testid="period-kpi-records"]').text()).not.toContain('未全部完成')
    demoWrapper.unmount()

    authState.user = { id: 'u-super', roles: ['super_admin'], is_demo_account: true }
    authState.userRoles = ['super_admin']
    const superWrapper = mountOverview()
    await flushPromises()
    expect(superWrapper.get('[data-testid="period-kpi-records"]').text()).toContain('未全部完成 2 份')
    superWrapper.unmount()
  })
})
