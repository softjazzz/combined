import { flushPromises, mount } from '@vue/test-utils'
import { RangePicker, Select } from 'ant-design-vue'
import { defineComponent, h } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  downloadBlob: vi.fn(),
  exportFilteredLuxian0609RecordResults: vi.fn(),
  getRaw: vi.fn(),
  postRaw: vi.fn(),
  requestRaw: vi.fn(),
}))
const routeState = vi.hoisted(() => ({
  path: '/workstation-v4/records/running',
  query: {} as Record<string, string>,
}))

vi.mock('@/api/clinicalSources', () => ({
  clinicalSourcesApi: { options: vi.fn(async () => ({ default_source: 'legacy_pg', sources: [
    { id: 'legacy_pg', name: '原有数据源', enabled: true },
    { id: 'independent_cdm', name: '服务器CDM', enabled: true },
  ] })) },
}))

vi.mock('@/services/apiService', () => ({
  ApiService: {
    getRaw: mocks.getRaw,
    postRaw: mocks.postRaw,
    requestRaw: mocks.requestRaw,
  },
}))

vi.mock('@/services/sichuan-rule-workspace-service', () => ({
  exportFilteredLuxian0609RecordResults: mocks.exportFilteredLuxian0609RecordResults,
}))

vi.mock('@/views/workstation-v4/customer-sample-validation/batchExport', () => ({
  downloadBlob: mocks.downloadBlob,
}))

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
}))

const authState = vi.hoisted(() => ({
  user: {
    id: 'qc-result-list-test',
    email: 'qc-result-list-test@example.com',
    is_demo_account: false,
    roles: ['sync_admin'] as string[],
  },
}))

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => authState,
}))

import QcRecordResultListView from '@/views/workstation-v4/QcRecordResultListView.vue'
import QcRunSelectedControl from '@/views/workstation-v4/components/qc/QcRunSelectedControl.vue'
import QcRecordReviewPreview from '@/views/workstation-v4/components/qc/QcRecordReviewPreview.vue'
import QCRecordCompareWorkbench from '@/views/workstation-v4/semantic-rules/components/QCRecordCompareWorkbench.vue'

const ResultDrawerStub = defineComponent({
  name: 'QCRecordResultComparisonDrawer',
  props: {
    open: { type: Boolean, default: false },
    focus: { type: Object, default: null },
    presentationMode: { type: String, default: 'flat' },
    loadJobMetadata: { type: Boolean, default: true },
  },
  emits: ['close'],
  setup(props) {
    return () => h('div', { 'data-testid': 'result-drawer-stub', 'data-open': String(props.open) })
  },
})

const ResultAnalysisStub = defineComponent({
  name: 'QcRecordResultAnalysisPanel',
  props: { carePhase: { type: String, required: true } },
  emits: ['open-result'],
  setup(_, { emit }) {
    return () =>
      h(
        'button',
        {
          type: 'button',
          'data-testid': 'result-analysis-stub',
          onClick: () =>
            emit('open-result', {
              institute_id: 'H-analysis',
              patient_id: 'P-analysis',
              visit_id: 'V-analysis',
              patient_name: '患者分析',
              department: '康复科',
              completed_at: '2026-08-19T08:00:00+00:00',
            }),
        },
        '分析下钻',
      )
  },
})

const mountedWrappers: Array<{ unmount: () => void }> = []

function mockWorkstationResponse<T extends {
  data: {
    records: ReadonlyArray<{ record_key: string; latest_qc_summary?: object }>
    qc_summary: object
  }
}>(payload: T) {
  const { qc_summary, records, ...list } = payload.data
  mocks.getRaw.mockResolvedValue({
    data: { ...list, records: records.map(({ latest_qc_summary: _summary, ...row }) => row) },
  })
  mocks.postRaw.mockImplementation(async (_url: string, body: { record_keys: string[] }) => {
    const requested = new Set(body.record_keys)
    return {
      data: {
        qc_summary,
        records: records.filter((row) => requested.has(row.record_key))
          .map((row) => ({ recordKey: row.record_key, latest_qc_summary: row.latest_qc_summary })),
      },
    }
  })
}

function response() {
  return {
    data: {
      records: [
        {
          id: 'V-priority',
          record_key: '["H","P","V-priority"]',
          institute_id: 'H',
          patient_id: 'P',
          visit_id: 'V-priority',
          patient_name: '患者甲',
          sex: '女',
          age: 68,
          department: '重症医学科',
          admission_date: '2026-08-09 08:00',
          discharge_date: '2026-08-12 10:00',
          source_state: { status: 'unknown' },
          latest_qc_summary: {
            status: 'ready',
            completed_at: '2026-08-12 11:30',
            status_counts: { non_compliant: 2, data_gap: 1, uncertain: 3 },
          },
        },
        {
          id: 'V-data-gap',
          record_key: '["H","P","V-data-gap"]',
          institute_id: 'H',
          patient_id: 'P',
          visit_id: 'V-data-gap',
          patient_name: '患者乙',
          latest_qc_summary: {
            status: 'ready',
            completed_at: '2026-08-12 11:32',
            status_counts: { data_gap: 2 },
          },
        },
        {
          id: 'V-uncertain',
          record_key: '["H","P","V-uncertain"]',
          institute_id: 'H',
          patient_id: 'P',
          visit_id: 'V-uncertain',
          patient_name: '患者丙',
          latest_qc_summary: { status: 'ready', status_counts: { uncertain: 1 } },
        },
        {
          id: 'V-not-run',
          record_key: '["H","P","V-not-run"]',
          institute_id: 'H',
          patient_id: 'P',
          visit_id: 'V-not-run',
          patient_name: '患者丁',
          latest_qc_summary: { status: 'not_run' },
        },
        {
          id: 'V-technical',
          record_key: '["H","P","V-technical"]',
          institute_id: 'H',
          patient_id: 'P',
          visit_id: 'V-technical',
          patient_name: '患者戊',
          source_state: { status: 'pending' },
          latest_qc_summary: { status: 'technical_error' },
        },
        {
          id: 'missing-triple-coordinate',
          record_key: '["H","P","missing"]',
          visit_id: 'missing',
          patient_name: '不得展示',
        },
      ],
      departments: [{ name: '重症医学科', total: 6 }],
      total: 6,
      page: 1,
      qc_summary: {
        total_records: 20,
        ready_records: 14,
        status_counts: { non_compliant: 4, data_gap: 5 },
      },
    },
  }
}

function mountView(carePhase: 'inpatient' | 'discharged' = 'inpatient') {
  const wrapper = mount(QcRecordResultListView, {
    attachTo: document.body,
    props: { carePhase },
    global: {
      stubs: {
        QCRecordResultComparisonDrawer: ResultDrawerStub,
        QcRecordResultAnalysisPanel: ResultAnalysisStub,
        QcRecordReviewPreview: true,
        QCRecordCompareWorkbench: true,
      },
    },
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

describe('QcRecordResultListView', () => {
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
    window.sessionStorage.clear()
    authState.user = {
      id: 'qc-result-list-test',
      email: 'qc-result-list-test@example.com',
      is_demo_account: false,
      roles: ['sync_admin'],
    }
    routeState.path = '/workstation-v4/records/running'
    routeState.query = {}
    mockWorkstationResponse(response())
    mocks.exportFilteredLuxian0609RecordResults.mockResolvedValue({
      success: true,
      data: new Blob(['xlsx']),
    })
  })

  it('归一化后的失败状态和未全部完成计数实际渲染到列表', async () => {
    const payload = response()
    const failed = payload.data.records[0]
    Object.assign(failed.latest_qc_summary, {
      status: 'failed', execution_status: 'failed', total_rule_count: 0,
      failed_rule_count: 2, failed_rule_ids: ['LX0609-06-01-04', 'LX0609-06-01-05'],
      status_counts: {},
    })
    Object.assign(payload.data, { qc_summary: {
      total_records: 6, ready_records: 3, failed_records: 1,
    } })
    mockWorkstationResponse(payload)
    const wrapper = mountView('inpatient')
    await flushPromises()
    expect(wrapper.text()).toContain('执行失败')
    expect(wrapper.text()).toContain('2 项失败')
    expect(wrapper.get('.review-metric--failed').text()).toContain('未全部完成1份')
  })

  it.each([
    ['/workstation-v5/records/running', false],
    ['/workstation-v4/records/running', true],
  ] as const)('%s 的任务元数据读取开关为 %s', async (path, expected) => {
    routeState.path = path
    const wrapper = mountView('inpatient')
    await flushPromises()
    expect(wrapper.getComponent(ResultDrawerStub).props('loadJobMetadata')).toBe(expected)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    mountedWrappers
      .splice(0)
      .reverse()
      .forEach((wrapper) => wrapper.unmount())
    vi.useRealTimers()
    document.body.innerHTML = ''
  })

  it.each([
    ['inpatient', '运行病历质控', '固定范围：在院', 'admission', '在院病历 · 质控结果'],
    ['discharged', '终末病历质控', '固定范围：已出院', 'discharge', '已出院病历 · 质控结果'],
  ] as const)(
    '固定 %s 服务端范围、保留主标题且不展示范围说明',
    async (carePhase, title, scope, dateField, removedEyebrow) => {
      const wrapper = mountView(carePhase)
      await flushPromises()

      expect(wrapper.text()).toContain(title)
      if (carePhase === 'inpatient') {
        expect(wrapper.get('.review-workbench-scope').text()).toBe('在院')
        expect(wrapper.get('.review-workbench-scope').attributes('title')).toBe(scope)
      } else {
        expect(wrapper.get('.review-workbench-scope').text()).toBe('已出院')
        expect(wrapper.get('.review-workbench-scope').attributes('title')).toBe(scope)
      }
      expect(wrapper.find('.qc-record-result-list-view__header').text()).not.toContain(
        removedEyebrow,
      )
      expect(wrapper.find('.qc-record-result-list-view__header').text()).not.toContain(
        '仅展示当前范围内病历的最新质控结果，不混入其他业务流程。',
      )
      expect(mocks.getRaw).toHaveBeenCalledWith(
        '/api/medical-records/workstation',
        {
          qc_summary_mode: 'deferred',
          page: 1,
          page_size: 15,
          source_id: 'independent_cdm',
          date_field: dateField,
          hospital_status: carePhase,
        },
        { signal: expect.any(AbortSignal) },
      )
      expect(mocks.postRaw).toHaveBeenCalledWith(
        '/api/medical-records/workstation/qc-summary',
        {
          record_keys: response().data.records.map((row) => row.record_key),
          include_totals: false,
        },
        { params: { source_id: 'independent_cdm', date_field: dateField, hospital_status: carePhase },
          signal: expect.any(AbortSignal) },
      )
      expect(mocks.postRaw).toHaveBeenCalledWith(
        '/api/medical-records/workstation/qc-summary',
        { record_keys: [], include_totals: true },
        { params: { source_id: 'independent_cdm', date_field: dateField, hospital_status: carePhase },
          signal: expect.any(AbortSignal) },
      )
    },
  )

  it('运行和终末页共用复核布局，保留各自日期范围', async () => {
    const wrapper = mountView('inpatient')
    await flushPromises()
    expect(wrapper.classes()).toContain('running-qc-refined')
    expect(
      wrapper.findAll('.qc-record-result-list-view__field-label').map((label) => label.text()),
    ).toEqual(['数据源', '关键词', '科室', '入院日期'])
    expect(
      wrapper
        .find('.qc-record-result-list-view__filters .qc-record-result-list-view__export-trigger')
        .exists(),
    ).toBe(false)
    expect(wrapper.find('.qc-record-result-list-view__selected-count').exists()).toBe(false)
    const preview = wrapper.getComponent(QcRecordReviewPreview)
    const initialRow = preview.props('row')
    await wrapper.get('input[aria-label="选择患者甲"]').setValue(true)
    expect(wrapper.get('.qc-record-result-list-view__selected-count').text()).toBe('已选 1 份')
    await wrapper.get('[data-testid="qc-result-clear-selection"]').trigger('click')
    expect(wrapper.find('.qc-record-result-list-view__selected-count').exists()).toBe(false)
    expect(wrapper.getComponent(QcRunSelectedControl).props('recordRefs')).toEqual([])
    expect(preview.props('row')).toEqual(initialRow)

    const finalView = mountView('discharged')
    await flushPromises()
    expect(finalView.classes()).toContain('running-qc-refined')
    expect(finalView.find('.qc-record-result-list-view__list-heading').exists()).toBe(true)
    expect(
      finalView.findAll('.qc-record-result-list-view__field-label').map((label) => label.text()),
    ).toEqual(['数据源', '关键词', '科室', '出院日期'])
    expect(finalView.getComponent(QcRecordReviewPreview).props('carePhase')).toBe('discharged')
    expect(finalView.findAllComponents(QcRunSelectedControl)).toHaveLength(1)
  })

  it('使用服务端全量汇总，并只展示三坐标和 recordKey 完整的病历行', async () => {
    const wrapper = mountView('inpatient')
    await flushPromises()

    expect(wrapper.findAll('.review-workbench-metrics strong').map((item) => item.text())).toEqual([
      '20',
      '14',
      '4',
      '5',
    ])
    expect(
      wrapper
        .findAll('.review-workbench-metrics > div > span:first-child')
        .map((item) => item.text()),
    ).toEqual(['纳入病历', '已完成质控', '确定问题', '数据不足'])
    expect(wrapper.findAll('tbody tr[data-record-key]')).toHaveLength(5)
    expect(wrapper.find('.qc-record-result-table__avatar').exists()).toBe(true)
    expect(wrapper.text()).toContain('患者乙')
    expect(wrapper.text()).not.toContain('不得展示')
    expect(wrapper.text()).not.toContain('来源未知')
    expect(wrapper.text()).not.toContain('资料完整')
  })

  it('区分列表读取失败和后台质控摘要失败，并支持重试列表', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      mocks.getRaw.mockRejectedValueOnce(new Error('合成列表失败'))
      mocks.postRaw.mockRejectedValueOnce(new Error('合成摘要失败'))
      const wrapper = mountView()
      await flushPromises()

      expect(wrapper.get('[role="alert"]').text()).toContain('病历列表加载失败')
      expect(wrapper.text()).not.toContain('暂无符合当前范围的病历')
      await wrapper.get('[data-testid="qc-result-retry-list"]').trigger('click')
      await flushPromises()

      expect(wrapper.text()).toContain('质控摘要暂不可用')
      expect(wrapper.text()).not.toContain('病历列表加载失败')
      expect(wrapper.findAll('tbody tr[data-record-key]')).toHaveLength(5)
    } finally {
      consoleError.mockRestore()
    }
  })

  it('预览焦点与多选独立，刷新移除原病历后回到有效首行', async () => {
    const wrapper = mountView('inpatient')
    await flushPromises()
    const preview = wrapper.getComponent(QcRecordReviewPreview)
    const firstKey = preview.props('row')!.recordKey
    await wrapper.get('input[aria-label="选择患者甲"]').setValue(true)
    expect(preview.props('row')!.recordKey).toBe(firstKey)
    const target = wrapper
      .findAll('tbody tr[data-record-key]')
      .find((row) => row.attributes('data-record-key').includes('V-priority'))!
    await target.trigger('click')
    expect(preview.props('row')!.visitId).toBe('V-priority')
    expect(wrapper.getComponent(ResultDrawerStub).props('open')).toBe(false)
    const payload = response()
    payload.data.records = payload.data.records.filter((record) => record.visit_id === 'V-data-gap')
    mockWorkstationResponse(payload)
    await wrapper.get('.qc-record-result-list-view__refresh-button').trigger('click')
    await flushPromises()
    expect(preview.props('row')!.visitId).toBe('V-data-gap')
  })

  it('切换结果分析不销毁运行任务的进度挂载节点', async () => {
    const wrapper = mountView('inpatient')
    await flushPromises()
    const target = wrapper.get('#qc-record-result-task-status-inpatient').element
    await wrapper.get('[data-testid="qc-result-view-analysis"]').trigger('click')
    expect(wrapper.get('#qc-record-result-task-status-inpatient').element).toBe(target)
    await wrapper.get('[data-testid="qc-result-view-records"]').trigger('click')
    expect(wrapper.get('#qc-record-result-task-status-inpatient').element).toBe(target)
    expect(wrapper.findAll('#qc-record-result-task-status-inpatient')).toHaveLength(1)
  })

  it('按 Canonical 摘要严格区分临床问题、资料待核实、待判断、未质控和交付异常', async () => {
    const wrapper = mountView('inpatient')
    await flushPromises()

    expect(wrapper.get('.review-metric--priority').text()).toBe('确定问题4项')
    expect(wrapper.text()).toContain('确定问题 2')
    expect(wrapper.text()).toContain('数据不足 1 · 需人工复核 3')
    expect(wrapper.text()).toContain('数据不足')
    expect(wrapper.text()).toContain('需人工复核')
    expect(wrapper.text()).toContain('暂无结果')
    expect(wrapper.text()).toContain('请复核结果交付')
  })

  it('最近质控时间按北京时间展示，且已带时区的时间不重复转换', async () => {
    const payload = response()
    payload.data.records[0]!.latest_qc_summary!.completed_at = '2026-08-17T08:49:00'
    payload.data.records[1]!.latest_qc_summary!.completed_at = '2026-08-17T16:49:00+08:00'
    mockWorkstationResponse(payload)

    const wrapper = mountView('inpatient')
    await flushPromises()

    const renderedTimes = wrapper
      .findAll('tbody tr[data-record-key] td:nth-child(5)')
      .map((item) => item.text())
    expect(renderedTimes.slice(0, 2)).toEqual(['2026-08-17 16:49', '2026-08-17 16:49'])
    expect(wrapper.getComponent(QcRecordReviewPreview).props('row')?.admissionTime).toBe(
      '2026-08-09 08:00',
    )
  })

  it('关键词、科室和日期过滤重置为第一页并只使用服务端请求', async () => {
    const wrapper = mountView('discharged')
    await flushPromises()
    await wrapper.get('input[aria-label="关键词筛选"]').setValue('患者甲')
    wrapper.getComponent(RangePicker).vm.$emit('update:value', ['2026-08-01', '2026-08-10'])
    const department = wrapper.getComponent(Select)
    department.vm.$emit('update:value', '重症医学科')
    department.vm.$emit('change', '重症医学科')
    await flushPromises()

    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      {
        qc_summary_mode: 'deferred',
        page: 1,
        page_size: 15,
        source_id: 'independent_cdm',
        date_field: 'discharge',
        dept: '重症医学科',
        keyword: '患者甲',
        start_date: '2026-08-01',
        end_date: '2026-08-10',
        hospital_status: 'discharged',
      },
      { signal: expect.any(AbortSignal) },
    )
  })

  it('日期选择允许开放区间，并清除已应用的日期筛选', async () => {
    const wrapper = mountView()
    await flushPromises()
    const picker = wrapper.getComponent(RangePicker)
    expect(picker.props('allowEmpty')).toEqual([true, true])

    picker.vm.$emit('update:value', [null, '2026-08-10'])
    await flushPromises()
    const [, openRangeParams] = mocks.getRaw.mock.lastCall!
    expect(openRangeParams).toMatchObject({ date_field: 'admission', end_date: '2026-08-10', page: 1 })
    expect(openRangeParams).not.toHaveProperty('start_date')

    picker.vm.$emit('update:value', null)
    await flushPromises()
    const [, clearedParams] = mocks.getRaw.mock.lastCall!
    expect(clearedParams).not.toHaveProperty('start_date')
    expect(clearedParams).not.toHaveProperty('end_date')
  })

  it.each(['inpatient', 'discharged'] as const)('%s 清除关键词并重置筛选时回查第一页', async (phase) => {
    const wrapper = mountView(phase)
    await flushPromises()
    const input = wrapper.get('input[aria-label="关键词筛选"]')
    await input.setValue('合成关键词')
    const picker = wrapper.getComponent(RangePicker)
    picker.vm.$emit('update:value', [null, '2026-08-10'])
    const department = wrapper.getComponent(Select)
    department.vm.$emit('update:value', '重症医学科')
    department.vm.$emit('change', '重症医学科')
    await flushPromises()

    await wrapper.get('.ant-input-clear-icon').trigger('click')
    await flushPromises()
    const [, afterClear] = mocks.getRaw.mock.lastCall!
    expect(afterClear).not.toHaveProperty('keyword')
    expect(afterClear).toMatchObject({ page: 1, dept: '重症医学科', end_date: '2026-08-10' })

    await wrapper.get('[data-testid="qc-result-reset-filters"]').trigger('click')
    await flushPromises()
    const [, afterReset] = mocks.getRaw.mock.lastCall!
    expect(afterReset).not.toHaveProperty('dept')
    expect(afterReset).not.toHaveProperty('end_date')
    expect(afterReset).toMatchObject({
      page: 1,
      hospital_status: phase,
      date_field: phase === 'inpatient' ? 'admission' : 'discharge',
    })
  })

  it('按当前服务端筛选导出完整终末病历Excel，不使用当前页行拼接', async () => {
    const wrapper = mountView('discharged')
    await flushPromises()
    await wrapper.get('input[aria-label="关键词筛选"]').setValue('患者甲')
    wrapper.getComponent(RangePicker).vm.$emit('update:value', ['2026-08-01', '2026-08-10'])
    const department = wrapper.getComponent(Select)
    department.vm.$emit('update:value', '重症医学科')
    department.vm.$emit('change', '重症医学科')
    await flushPromises()

    await wrapper.get('[data-testid="qc-result-export-trigger"]').trigger('click')
    await wrapper.get('[data-testid="qc-result-export-filtered"]').trigger('click')
    await flushPromises()

    expect(mocks.exportFilteredLuxian0609RecordResults).toHaveBeenCalledWith({
      scope: 'final',
      department: '重症医学科',
      date_field: 'discharge',
      start_date: '2026-08-01',
      end_date: '2026-08-10',
      keyword: '患者甲',
    })
    expect(mocks.downloadBlob).toHaveBeenCalledWith(expect.any(Blob), '终末病历质控-当前筛选.xlsx')
  })

  it('未勾选病历时只禁用导出所选，仍可导出当前筛选结果', async () => {
    const wrapper = mountView('discharged')
    await flushPromises()

    await wrapper.get('[data-testid="qc-result-export-trigger"]').trigger('click')

    expect(wrapper.get('[data-testid="qc-result-export-selected"]').attributes('disabled')).toBe('')
    expect(
      wrapper.get('[data-testid="qc-result-export-filtered"]').attributes('disabled'),
    ).toBeUndefined()
  })

  it('按勾选病历的三坐标精确导出Excel，不回退当前筛选或visitId单键', async () => {
    const wrapper = mountView('discharged')
    await flushPromises()

    await wrapper.get('input[aria-label="选择患者甲"]').setValue(true)
    await wrapper.get('[data-testid="qc-result-export-trigger"]').trigger('click')
    await wrapper.get('[data-testid="qc-result-export-selected"]').trigger('click')
    await flushPromises()

    expect(mocks.exportFilteredLuxian0609RecordResults).toHaveBeenCalledWith({
      scope: 'final',
      date_field: 'discharge',
      record_refs: [
        {
          institute_id: 'H',
          patient_id: 'P',
          visit_id: 'V-priority',
        },
      ],
    })
    expect(mocks.downloadBlob).toHaveBeenCalledWith(expect.any(Blob), '终末病历质控-所选1份.xlsx')
  })

  it('相同 visitId 的两份病历按 recordKey 定位，并向抽屉传入所选行的完整三坐标', async () => {
    mockWorkstationResponse({
      data: {
        ...response().data,
        records: [
          {
            id: 'V-shared',
            record_key: '["H-1","P-1","V-shared"]',
            institute_id: 'H-1',
            patient_id: 'P-1',
            visit_id: 'V-shared',
            patient_name: '患者甲',
            department: '重症医学科',
            latest_qc_summary: { status: 'ready', completed_at: '2026-08-09T08:01:02.123456' },
          },
          {
            id: 'V-shared',
            record_key: '["H-2","P-2","V-shared"]',
            institute_id: 'H-2',
            patient_id: 'P-2',
            visit_id: 'V-shared',
            patient_name: '患者乙',
            department: '康复科',
            latest_qc_summary: { status: 'ready', completed_at: '2026-08-09T09:02:03.654321' },
          },
        ],
        total: 2,
      },
    })
    const wrapper = mountView()
    await flushPromises()

    const rows = wrapper.findAll('tbody tr[data-record-key]')
    // 整行点击只切换右侧预览，不打开抽屉（保持后端分页顺序，H-2 为第 2 行）
    await rows[1]!.trigger('click')

    const preview = wrapper.getComponent(QcRecordReviewPreview)
    expect(preview.props('row')).toMatchObject({
      instituteId: 'H-2',
      patientId: 'P-2',
      visitId: 'V-shared',
    })
    expect(wrapper.getComponent(ResultDrawerStub).props('open')).toBe(false)
    preview.vm.$emit('open-full', preview.props('row')!.recordKey)
    await flushPromises()

    const drawer = wrapper.getComponent(ResultDrawerStub)
    expect(drawer.props('open')).toBe(true)
    expect(drawer.props('presentationMode')).toBe('grouped')
    expect(drawer.props('focus')).toMatchObject({
      instituteId: 'H-2',
      patientId: 'P-2',
      patientName: '患者乙',
      visitId: 'V-shared',
      recordId: 'V-shared',
    })
    expect(String((drawer.props('focus') as { label: string }).label)).toContain('患者乙')
    expect((drawer.props('focus') as { listQcTime: string }).listQcTime).toContain('2026-08-09 17:02')
  })

  it('从首页携带三坐标键进入时按住院号服务端检索，并自动打开该病历质控结果', async () => {
    routeState.query = {
      record_key: '["H","P","V-priority"]',
      visit_id: 'V-priority',
    }

    const wrapper = mountView('discharged')
    await flushPromises()

    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      {
        qc_summary_mode: 'deferred',
        page: 1,
        page_size: 15,
        source_id: 'independent_cdm',
        date_field: 'discharge',
        keyword: 'V-priority',
        hospital_status: 'discharged',
      },
      { signal: expect.any(AbortSignal) },
    )
    const drawer = wrapper.getComponent(ResultDrawerStub)
    expect(drawer.props('open')).toBe(true)
    expect(drawer.props('focus')).toMatchObject({
      instituteId: 'H',
      patientId: 'P',
      visitId: 'V-priority',
      recordId: 'V-priority',
    })
  })

  it('未质控病历显示暂无结果并留在当前页，不发起抽屉读取', async () => {
    const wrapper = mountView()
    await flushPromises()

    const notRunRow = wrapper
      .findAll('tbody tr[data-record-key]')
      .find((row) => row.attributes('data-record-key').includes('V-not-run'))!
    expect(notRunRow.text()).toContain('暂无结果')
    await notRunRow.trigger('click')

    expect(wrapper.getComponent(QcRecordReviewPreview).props('row')?.resultStatus).toBe('not-run')
    expect(wrapper.getComponent(ResultDrawerStub).props('open')).toBe(false)
  })

  it('不展示任务、批量、生成、编码、结算或整改入口，已保存结果在当前页打开分组抽屉', async () => {
    const wrapper = mountView('discharged')
    await flushPromises()
    const text = wrapper.text()

    ;['开始质控', '重新质控', '批量', '生成首页', '编码质控', '结算质控', '整改'].forEach(
      (forbidden) => {
        expect(text).not.toContain(forbidden)
      },
    )
    await wrapper
      .findComponent({ name: 'QcRecordResultTable' })
      .vm.$emit('open-result', '["H","P","V-priority"]')
    expect(wrapper.getComponent(ResultDrawerStub).props('open')).toBe(false)
    expect(wrapper.getComponent(QcRecordReviewPreview).props('row')?.visitId).toBe('V-priority')
    await wrapper
      .getComponent(QcRecordReviewPreview)
      .vm.$emit('open-full', '["H","P","V-priority"]')
    expect(wrapper.getComponent(ResultDrawerStub).props('open')).toBe(true)
    expect(wrapper.text()).not.toContain('下一闭环接入')
  })

  it('行内查看结果仍打开当前行的完整质控结果', async () => {
    const wrapper = mountView('discharged')
    await flushPromises()
    expect(wrapper.getComponent(ResultDrawerStub).props('open')).toBe(false)
    await wrapper
      .get('tbody tr[data-record-key] [data-testid="open-saved-result"]')
      .trigger('click')
    await flushPromises()
    expect(wrapper.getComponent(ResultDrawerStub).props('open')).toBe(true)
  })

  it.each([
    ['inpatient', false], ['discharged', false], ['discharged', true],
  ] as const)('%s 可打开当前病历（摘要读取中=%s）', async (phase, summaryPending) => {
    if (summaryPending) {
      mocks.postRaw.mockImplementation(() => new Promise(() => {}))
    }
    mocks.requestRaw.mockResolvedValueOnce({ data: { documents: [] } })
    const wrapper = mountView(phase)
    await flushPromises()
    const row = wrapper.get('tr[data-record-key*="V-not-run"]')
    expect(row.find('[data-testid="open-saved-result"]').exists()).toBe(summaryPending)
    if (summaryPending) {
      expect(row.text()).toContain('质控摘要加载中')
      expect(wrapper.findAll('.review-workbench-metrics strong').map((item) => item.text()))
        .toEqual(['6', '—', '—', '—'])
    }
    vi.useFakeTimers()
    await row.get('.qc-record-result-table__view-button').trigger('click')
    await flushPromises()
    expect(document.body.querySelector('.hospital-loading.fills-reading-area')).not.toBeNull()
    await vi.advanceTimersByTimeAsync(2000)
    const reader = wrapper.getComponent(QCRecordCompareWorkbench)
    expect(reader.props()).toMatchObject({
      visitId: 'V-not-run', instituteId: 'H', patientId: 'P',
      sourceView: 'current', documentOnly: true, feedbackAvailable: false,
    })
    expect(mocks.requestRaw).toHaveBeenCalledWith(expect.objectContaining({
      method: 'GET',
      url: '/api/v1/emr/V-not-run/documents',
      params: {
        institute_id: 'H', patient_id: 'P', visit_id: 'V-not-run',
        source_view: 'current', view: 'full', include_clinical_surgery: true,
        include_senior_directory_time: true,
      },
    }))
    expect(reader.props('jobId')).toBeUndefined()
    expect(wrapper.getComponent(ResultDrawerStub).props('open')).toBe(false)
    expect(wrapper.text()).not.toContain('这份病历暂无已保存质控结果')
  })

  it.each(['failed', 'partial_failed'] as const)(
    '失败轮 %s 打开详情时不得标记为质控完成', async (executionStatus) => {
      const data = response()
      Object.assign(data.data.records[0].latest_qc_summary, {
        status: executionStatus === 'failed' ? 'failed' : 'ready',
        execution_status: executionStatus, failed_rule_count: 2,
      })
      mockWorkstationResponse(data)
      const wrapper = mountView('discharged')
      await flushPromises()
      await wrapper.get('tr[data-record-key*="V-priority"] [data-testid="open-saved-result"]').trigger('click')
      const focus = wrapper.getComponent(ResultDrawerStub).props('focus') as { label: string; listQcTime: string }
      expect(focus.listQcTime).toContain('质控结束')
      expect(focus.listQcTime).not.toContain('质控完成')
    },
  )

  it.each(['inpatient', 'discharged'] as const)(
    '%s 任务终态刷新列表和预览，不重复订阅成功事件',
    async (carePhase) => {
      const wrapper = mountView(carePhase)
      await flushPromises()
      await wrapper.get('input[aria-label="选择患者甲"]').setValue(true)

      expect(wrapper.getComponent(QcRunSelectedControl).props('recordRefs')).toEqual([
        {
          institute_id: 'H',
          patient_id: 'P',
          visit_id: 'V-priority',
        },
      ])
      const requestsBeforeRefresh = mocks.getRaw.mock.calls.length
      const summariesBeforeRefresh = mocks.postRaw.mock.calls.length
      const previewRefreshKey = wrapper.getComponent(QcRecordReviewPreview).props('refreshKey')

      wrapper.getComponent(QcRunSelectedControl).vm.$emit('completed')
      await flushPromises()
      expect(mocks.getRaw.mock.calls.length).toBe(requestsBeforeRefresh)
      expect(mocks.postRaw.mock.calls.length).toBe(summariesBeforeRefresh)

      wrapper.getComponent(QcRunSelectedControl).vm.$emit('results-updated')
      await flushPromises()

      expect(mocks.getRaw.mock.calls.length).toBe(requestsBeforeRefresh + 1)
      expect(mocks.postRaw.mock.calls.length).toBe(summariesBeforeRefresh + 2)
      expect(mocks.postRaw.mock.calls[summariesBeforeRefresh][1]).toEqual({
        record_keys: response().data.records.map((row) => row.record_key),
        include_totals: false,
      })
      expect(mocks.postRaw.mock.calls[summariesBeforeRefresh + 1][1]).toEqual({
        record_keys: [],
        include_totals: true,
      })
      expect(wrapper.getComponent(QcRecordReviewPreview).props('refreshKey')).toBeGreaterThan(
        previewRefreshKey,
      )
      expect(wrapper.getComponent(QcRunSelectedControl).props('recordRefs')).toEqual([])
    },
  )

  it('东华来源暂不开放跨病例分析，不用旧库结果冒充当前来源', async () => {
    const wrapper = mountView('discharged')
    await flushPromises()
    expect(wrapper.get('[data-testid="qc-result-view-analysis"]').attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-testid="result-analysis-stub"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('东华CDM')
    wrapper.unmount()
  })

  it('功能演示账号与纯医生统一收口为客户已确认结论视图，超级管理员完整保留七状态与未完成/占位诊断', async () => {
    const payload = response()
    Object.assign(payload.data.records[1].latest_qc_summary, {
      status: 'ready',
      execution_status: 'partial_failed',
      execution_rule_count: 52,
      executable_result_count: 51,
      failed_rule_count: 1,
      paused_placeholder_count: 31,
      status_counts: { data_gap: 16 },
    })
    Object.assign(payload.data.qc_summary, {
      failed_records: 1,
      partial_failed_records: 2,
    })

    // 1. 功能演示账号（admin / qc_manager）：隐藏数据不足/未全部完成/质控部分完成/暂停占位，仅展示干净结论
    for (const demoRoles of [['admin', 'qc_manager'], ['qc_manager']]) {
      authState.user = {
        id: 'demo-qc-user',
        email: 'demo@example.com',
        is_demo_account: true,
        roles: demoRoles,
      }
      mockWorkstationResponse(payload)
      const demoWrapper = mountView('discharged')
      await flushPromises()

      expect(
        demoWrapper
          .findAll('.review-workbench-metrics > div > span:first-child')
          .map((item) => item.text()),
      ).toEqual(['纳入病历', '已完成质控', '确定问题'])
      expect(demoWrapper.find('.review-metric--dataGap').exists()).toBe(false)
      expect(demoWrapper.find('.review-metric--failed').exists()).toBe(false)
      expect(demoWrapper.text()).toContain('确定问题 2')
      expect(demoWrapper.text()).toContain('已合规')
      expect(demoWrapper.text()).toContain('未见确定问题')
      expect(demoWrapper.text()).not.toContain('数据不足')
      expect(demoWrapper.text()).not.toContain('质控部分完成')
      expect(demoWrapper.text()).not.toContain('暂停占位')
      expect(demoWrapper.text()).not.toContain('未完成 1 项')
      expect(demoWrapper.text()).not.toContain('需人工复核')
      demoWrapper.unmount()
    }

    // 2. 超级管理员（super_admin / sync_admin）：完整保留全部指标卡、数据不足与部分完成/占位诊断
    authState.user = {
      id: 'super-admin-user',
      email: 'super@example.com',
      is_demo_account: true,
      roles: ['super_admin'],
    }
    mockWorkstationResponse(payload)
    const superWrapper = mountView('discharged')
    await flushPromises()

    expect(
      superWrapper
        .findAll('.review-workbench-metrics > div > span:first-child')
        .map((item) => item.text()),
    ).toEqual(['纳入病历', '已完成质控', '未全部完成', '确定问题', '数据不足'])
    expect(superWrapper.find('.review-metric--dataGap').exists()).toBe(true)
    expect(superWrapper.find('.review-metric--failed').exists()).toBe(true)
    expect(superWrapper.text()).toContain('确定问题 2')
    expect(superWrapper.text()).toContain('数据不足 1 · 需人工复核 3')
    expect(superWrapper.text()).toContain('质控部分完成')
    expect(superWrapper.text()).toContain('暂停占位 31 项')
    superWrapper.unmount()

    // 3. 纯医生账号（非管理/质控角色）仍严格保持仅见确定问题，隐藏资料待核实与未全部完成指标卡
    authState.user = {
      id: 'real-doctor-user',
      email: 'doctor@hospital.local',
      is_demo_account: false,
      roles: ['doctor'],
    }
    mockWorkstationResponse(payload)

    const doctorWrapper = mountView('inpatient')
    await flushPromises()

    expect(
      doctorWrapper
        .findAll('.review-workbench-metrics > div > span:first-child')
        .map((item) => item.text()),
    ).toEqual(['纳入病历', '已完成质控', '确定问题'])
    expect(doctorWrapper.find('.review-metric--dataGap').exists()).toBe(false)
    expect(doctorWrapper.find('.review-metric--failed').exists()).toBe(false)
    expect(doctorWrapper.text()).toContain('确定问题 2')
    expect(doctorWrapper.text()).not.toContain('数据不足')
    expect(doctorWrapper.text()).not.toContain('待核实 1')
    expect(doctorWrapper.text()).not.toContain('待判断 3')
    expect(doctorWrapper.text()).not.toContain('资料同步待核实')
    doctorWrapper.unmount()
  })

  it('打开完整质控结果时转发 admissionTime 和 dischargeTime 到抽屉焦点', async () => {
    const wrapper = mountView('discharged')
    await flushPromises()

    await wrapper
      .get('tr[data-record-key*="V-priority"] [data-testid="open-saved-result"]')
      .trigger('click')
    await flushPromises()

    const drawer = wrapper.getComponent(ResultDrawerStub)
    expect(drawer.props('open')).toBe(true)
    expect(drawer.props('focus')).toMatchObject({
      visitId: 'V-priority',
      admissionTime: '2026-08-09 08:00',
      dischargeTime: '2026-08-12 10:00',
    })
  })

  it('导出当前筛选使用已提交筛选值而非草稿输入，且重置筛选同步清空主管医师', async () => {
    window.history.replaceState({}, '', '/workstation-v4/records/final?doctor=%E5%BC%A0%E5%8C%BB%E7%94%9F')
    try {
      const wrapper = mountView('discharged')
      await flushPromises()

      // 用户输入草稿关键词但未点击查询/回车
      await wrapper.get('input[aria-label="关键词筛选"]').setValue('未提交草稿')
      await wrapper.get('[data-testid="qc-result-export-trigger"]').trigger('click')
      await wrapper.get('[data-testid="qc-result-export-filtered"]').trigger('click')
      await flushPromises()

      expect(mocks.exportFilteredLuxian0609RecordResults).toHaveBeenCalledWith({
        scope: 'final',
        doctor: '张医生',
        date_field: 'discharge',
      })

      // 重置筛选应同时清空 activeDoctor
      await wrapper.get('[data-testid="qc-result-reset-filters"]').trigger('click')
      await flushPromises()
      const [, afterReset] = mocks.getRaw.mock.lastCall!
      expect(afterReset).not.toHaveProperty('doctor')
      expect(afterReset).not.toHaveProperty('keyword')
    } finally {
      window.history.replaceState({}, '', '/workstation-v4/records/running')
    }
  })

  it('二阶段摘要失败提示支持「重试摘要」，且导出提示展示在表格上方并区分错误态样式', async () => {
    mocks.postRaw.mockRejectedValueOnce(new Error('摘要接口超时'))
    const wrapper = mountView('inpatient')
    await flushPromises()

    expect(wrapper.text()).toContain('质控摘要暂不可用')
    const retrySummaryBtn = wrapper.get('[data-testid="qc-result-retry-summary"]')
    expect(retrySummaryBtn.text()).toContain('重试摘要')

    mockWorkstationResponse(response())
    await retrySummaryBtn.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="qc-result-retry-summary"]').exists()).toBe(false)

    mocks.exportFilteredLuxian0609RecordResults.mockResolvedValueOnce({
      success: false,
      message: '导出服务异常',
    })
    await wrapper.get('[data-testid="qc-result-export-trigger"]').trigger('click')
    await wrapper.get('[data-testid="qc-result-export-filtered"]').trigger('click')
    await flushPromises()

    const notice = wrapper.get('[data-testid="qc-result-notice"]')
    expect(notice.text()).toContain('导出服务异常')
    expect(notice.classes()).toContain('qc-record-result-list-view__notice--error')
    const split = wrapper.get('.review-workbench-split')
    expect(
      notice.element.compareDocumentPosition(split.element) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
  })

  it('根节点使用 div 避免嵌套 main，数据源以徽标呈现，导出菜单内部按 Esc 可关闭', async () => {
    const wrapper = mountView('inpatient')
    await flushPromises()

    expect(wrapper.element.tagName).toBe('DIV')
    expect(wrapper.find('main').exists()).toBe(false)
    expect(wrapper.get('.qc-record-result-list-view__source-badge').text()).toBe('东华CDM')

    const trigger = wrapper.get('[data-testid="qc-result-export-trigger"]')
    await trigger.trigger('click')
    expect(wrapper.find('[role="menu"]').exists()).toBe(true)

    const filteredOption = wrapper.get('[data-testid="qc-result-export-filtered"]')
    await filteredOption.trigger('keydown.esc')
    expect(wrapper.find('[role="menu"]').exists()).toBe(false)
  })

  it('仅携带 ?record_key= 深链且目标不在当前页时展示准确提示而非身份错误', async () => {
    routeState.query = {
      record_key: '["H","P","V-on-page-2"]',
    }

    const wrapper = mountView('inpatient')
    await flushPromises()

    const drawer = wrapper.getComponent(ResultDrawerStub)
    expect(drawer.props('open')).toBe(false)
    const notice = wrapper.get('[data-testid="qc-result-notice"]')
    expect(notice.text()).toBe('未在当前筛选页找到目标病历，请调整筛选条件或翻页查看')
    expect(notice.text()).not.toContain('无法确认当前病历身份')
  })

  it('手动刷新后自动清理已不在当前页范围的过期勾选 selectedRecordKeys', async () => {
    const wrapper = mountView('inpatient')
    await flushPromises()

    await wrapper.get('input[aria-label="选择患者甲"]').setValue(true)
    await wrapper.get('input[aria-label="选择患者乙"]').setValue(true)
    expect(wrapper.get('.qc-record-result-list-view__selected-count').text()).toBe('已选 2 份')

    // 刷新后患者甲（V-priority）离开当前页，仅保留患者乙（V-data-gap）
    const payload = response()
    payload.data.records = payload.data.records.filter((record) => record.visit_id === 'V-data-gap')
    mockWorkstationResponse(payload)

    await wrapper.get('.qc-record-result-list-view__refresh-button').trigger('click')
    await flushPromises()

    expect(wrapper.get('.qc-record-result-list-view__selected-count').text()).toBe('已选 1 份')
    expect(wrapper.getComponent(QcRunSelectedControl).props('recordRefs')).toEqual([
      {
        institute_id: 'H',
        patient_id: 'P',
        visit_id: 'V-data-gap',
      },
    ])
  })

  it('预览组件「原文核对」携带 ruleId 发射 open-full 时正常打开抽屉并记录规则焦点', async () => {
    const wrapper = mountView('inpatient')
    await flushPromises()

    const preview = wrapper.getComponent(QcRecordReviewPreview)
    preview.vm.$emit('open-full', '["H","P","V-priority"]', undefined, 'LX0609-01-01-01')
    await flushPromises()

    const drawer = wrapper.getComponent(ResultDrawerStub)
    expect(drawer.props('open')).toBe(true)
    expect(drawer.props('focus')).toMatchObject({
      instituteId: 'H',
      patientId: 'P',
      visitId: 'V-priority',
    })
    const setupState = (wrapper.vm as unknown as { $: { setupState: Record<string, unknown> } }).$.setupState
    expect(setupState.activeFocusRuleId).toBe('LX0609-01-01-01')

    drawer.vm.$emit('close')
    await flushPromises()
    expect(setupState.activeFocusRuleId).toBe('')
  })
})
