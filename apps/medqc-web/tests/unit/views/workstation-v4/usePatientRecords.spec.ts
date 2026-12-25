import { describe, expect, it, beforeEach, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'

const mocks = vi.hoisted(() => ({
  getRaw: vi.fn(),
  postRaw: vi.fn(),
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
  },
}))

import { usePatientRecords } from '@/views/workstation-v4/composables/usePatientRecords'

function mockWorkstationResponse() {
  mocks.postRaw.mockResolvedValue({ data: { records: [], qc_summary: { total_records: 1 } } })
  mocks.getRaw.mockResolvedValue({
    data: {
      records: [
        {
          id: 'V1',
          visitId: 'V1',
          name: '张三',
          department: '中医科',
          admissionDate: '2026-05-25',
          dischargeDate: '',
          dischargeDatetime: '2026-05-30 08:20:30',
          updateTime: '2026-05-30 09:10:11',
          sortTime: '2026-05-30 09:10:11',
        },
      ],
      departments: [
        { name: '全部科室', total: 1 },
        { name: '中医科', total: 1 },
      ],
      doctors: [
        { name: '全部主管医师', total: 1 },
        { name: '陈医师', total: 1 },
      ],
      total: 1,
      page: 1,
      pageSize: 15,
      totalPages: 1,
    },
  })
}

describe('usePatientRecords workstation filters', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.history.replaceState({}, '', '/')
    mockWorkstationResponse()
  })

  it('uses the analytics drill-down department from the URL for the server query when source=analytics', async () => {
    window.history.replaceState(
      {},
      '',
      '/workstation-v5?source=analytics&department=ICU&analytics_scope=final',
    )
    const records = usePatientRecords()

    await records.fetchData()

    expect(records.activeDept.value).toBe('ICU')
    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      {
        qc_summary_mode: 'deferred',
        page: 1,
        page_size: 15,
        source_id: 'independent_cdm',
        date_field: 'visit',
        dept: 'ICU',
        analytics_scope: 'final',
      },
      { signal: expect.any(AbortSignal) },
    )
  })

  it('does not forward analytics_* params when source=analytics is absent', async () => {
    window.history.replaceState(
      {},
      '',
      '/workstation-v5?department=ICU&analytics_scope=final&analytics_rule_id=R-1',
    )
    const records = usePatientRecords()

    await records.fetchData()

    expect(records.activeDept.value).toBe('ICU')
    const [, params] = mocks.getRaw.mock.calls[0]
    expect(params).toMatchObject({ dept: 'ICU' })
    expect(params).not.toHaveProperty('analytics_scope')
    expect(params).not.toHaveProperty('analytics_rule_id')
  })

  it('auto-falls back to the last valid page when current page becomes empty while total > 0', async () => {
    mocks.getRaw.mockReset()
    mocks.getRaw
      .mockResolvedValueOnce({
        data: {
          records: [],
          total: 20,
          page: 3,
          pageSize: 15,
        },
      })
      .mockResolvedValueOnce({
        data: {
          records: [
            {
              id: 'V-page2',
              visit_id: 'V-page2',
              record_key: '["H","P","V-page2"]',
              name: '第二页患者',
              department: '内科',
            },
          ],
          total: 20,
          page: 2,
          pageSize: 15,
        },
      })

    const records = usePatientRecords()
    records.currentPage.value = 3
    await records.refreshData()
    await flushPromises()

    expect(mocks.getRaw).toHaveBeenCalledTimes(2)
    expect(mocks.getRaw).toHaveBeenNthCalledWith(
      1,
      '/api/medical-records/workstation',
      expect.objectContaining({ page: 3, page_size: 15 }),
      { signal: expect.any(AbortSignal) },
    )
    expect(mocks.getRaw).toHaveBeenNthCalledWith(
      2,
      '/api/medical-records/workstation',
      expect.objectContaining({ page: 2, page_size: 15 }),
      { signal: expect.any(AbortSignal) },
    )
    expect(records.currentPage.value).toBe(2)
    expect(records.serverTotalPages.value).toBe(2)
    expect(records.allRecords.value.map((r) => r.visitId)).toEqual(['V-page2'])
    expect(records.loading.value).toBe(false)
    expect(mocks.postRaw).toHaveBeenCalledTimes(2)
    expect(mocks.postRaw).toHaveBeenNthCalledWith(
      1,
      '/api/medical-records/workstation/qc-summary',
      { record_keys: ['["H","P","V-page2"]'], include_totals: false },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    )
    expect(mocks.postRaw).toHaveBeenNthCalledWith(
      2,
      '/api/medical-records/workstation/qc-summary',
      { record_keys: [], include_totals: true },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    )
  })

  it('fetchData sends department, attending physician, keyword and date filters to backend', async () => {
    const records = usePatientRecords()
    records.activeDept.value = '中医科'
    records.activeDoctor.value = '陈医师'
    records.searchText.value = '张三'
    records.dateRange.value = ['2026-05-01', '2026-05-31']
    records.dateField.value = 'admission'
    records.hospFilter.value = 'inpatient'

    await records.fetchData(2, 10)

    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      {
        qc_summary_mode: 'deferred',
        page: 2,
        page_size: 10,
        source_id: 'independent_cdm',
        date_field: 'admission',
        dept: '中医科',
        doctor: '陈医师',
        keyword: '张三',
        start_date: '2026-05-01',
        end_date: '2026-05-31',
        hospital_status: 'inpatient',
      },
      { signal: expect.any(AbortSignal) },
    )
  })

  it('允许运行和终末页面以显式初始住院状态固定服务端范围', async () => {
    const runningRecords = usePatientRecords('inpatient')
    await runningRecords.fetchData()

    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      {
        qc_summary_mode: 'deferred',
        page: 1,
        page_size: 15,
        source_id: 'independent_cdm',
        date_field: 'visit',
        hospital_status: 'inpatient',
      },
      { signal: expect.any(AbortSignal) },
    )

    const finalRecords = usePatientRecords('discharged')
    await finalRecords.fetchData()

    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      {
        qc_summary_mode: 'deferred',
        page: 1,
        page_size: 15,
        source_id: 'independent_cdm',
        date_field: 'visit',
        hospital_status: 'discharged',
      },
      { signal: expect.any(AbortSignal) },
    )
  })

  it('switches hospital status through the backend from the first page without local filtering', async () => {
    const records = usePatientRecords()
    records.currentPage.value = 3

    records.selectHospFilter('discharged')
    await flushPromises()

    expect(records.currentPage.value).toBe(1)
    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      {
        qc_summary_mode: 'deferred',
        page: 1,
        page_size: 15,
        source_id: 'independent_cdm',
        date_field: 'visit',
        hospital_status: 'discharged',
      },
      { signal: expect.any(AbortSignal) },
    )
  })

  it('sends the explicit today-synced inpatient scope to the backend', async () => {
    const records = usePatientRecords()
    records.syncScope.value = 'today_inpatient'

    await records.fetchData()

    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      {
        qc_summary_mode: 'deferred',
        page: 1,
        page_size: 15,
        source_id: 'independent_cdm',
        date_field: 'visit',
        sync_scope: 'today_inpatient',
      },
      { signal: expect.any(AbortSignal) },
    )
  })

  it('requests inpatient length-of-stay sorting from the first page', async () => {
    const records = usePatientRecords()
    records.hospFilter.value = 'inpatient'
    records.currentPage.value = 3

    records.selectInpatientSort('longest')
    await flushPromises()

    expect(records.currentPage.value).toBe(1)
    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      {
        qc_summary_mode: 'deferred',
        page: 1,
        page_size: 15,
        source_id: 'independent_cdm',
        date_field: 'visit',
        hospital_status: 'inpatient',
        inpatient_sort: 'longest',
      },
      { signal: expect.any(AbortSignal) },
    )
  })

  it('keeps backend sort time metadata for displaying newest synced records first', async () => {
    const records = usePatientRecords()

    await records.fetchData()

    expect(records.allRecords.value[0].updateTime).toBe('2026-05-30 09:10:11')
    expect(records.allRecords.value[0].sortTime).toBe('2026-05-30 09:10:11')
    expect(records.allRecords.value[0].dischargeDatetime).toBe('2026-05-30 08:20:30')
    expect(records.allRecords.value[0].dischargeDate).toBe('2026-05-30')
  })

  it('retains the backend triple record key instead of reducing a record to visit ID', async () => {
    mocks.getRaw.mockResolvedValueOnce({
      data: {
        records: [
          {
            id: 'V1',
            visit_id: 'V1',
            record_key: '["H-2","P-2","V1"]',
            name: '李四',
            department: '外科',
          },
        ],
        total: 1,
        page: 1,
      },
    })
    const records = usePatientRecords()

    await records.fetchData()

    expect(records.allRecords.value[0]).toMatchObject({
      id: 'V1',
      visitId: 'V1',
      recordKey: '["H-2","P-2","V1"]',
    })
  })

  it('selectDept resets page and triggers backend query', async () => {
    const records = usePatientRecords()
    records.currentPage.value = 3
    records.activeDoctor.value = '陈医师'

    records.selectDept('普通外科')
    await flushPromises()

    expect(records.currentPage.value).toBe(1)
    expect(records.activeDoctor.value).toBe('全部主管医师')
    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      {
        qc_summary_mode: 'deferred',
        page: 1,
        page_size: 15,
        source_id: 'independent_cdm',
        date_field: 'visit',
        dept: '普通外科',
      },
      { signal: expect.any(AbortSignal) },
    )
  })

  it('selectDoctor resets page and applies the server-side attending physician filter', async () => {
    const records = usePatientRecords()
    records.currentPage.value = 3

    records.selectDoctor('陈医师')
    await flushPromises()

    expect(records.currentPage.value).toBe(1)
    expect(records.activeDoctor.value).toBe('陈医师')
    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      {
        qc_summary_mode: 'deferred',
        page: 1,
        page_size: 15,
        source_id: 'independent_cdm',
        date_field: 'visit',
        doctor: '陈医师',
      },
      { signal: expect.any(AbortSignal) },
    )
    expect(records.doctors.value).toEqual([
      { name: '全部主管医师', total: 1 },
      { name: '陈医师', total: 1 },
    ])
  })

  it('resetFilters clears department, search and date filters', () => {
    const records = usePatientRecords()
    records.activeDept.value = '普通外科'
    records.activeDoctor.value = '陈医师'
    records.searchText.value = '李四'
    records.dateRange.value = ['2026-05-01', '2026-05-31']
    records.dateField.value = 'discharge'
    records.hospFilter.value = 'inpatient'
    records.syncScope.value = 'today_inpatient'
    records.currentPage.value = 5

    records.resetFilters()

    expect(records.activeDept.value).toBe('全部科室')
    expect(records.activeDoctor.value).toBe('全部主管医师')
    expect(records.searchText.value).toBe('')
    expect(records.dateRange.value).toBeNull()
    expect(records.dateField.value).toBe('visit')
    expect(records.hospFilter.value).toBe('all')
    expect(records.syncScope.value).toBe('all')
    expect(records.currentPage.value).toBe(1)
  })

  it('过期请求不会覆盖较新筛选响应或其全量汇总', async () => {
    let resolveFirst: ((value: unknown) => void) | undefined
    const firstResponse = new Promise((resolve) => {
      resolveFirst = resolve
    })
    mocks.getRaw.mockReset()
    mocks.getRaw.mockImplementationOnce(() => firstResponse)
    mocks.getRaw.mockResolvedValueOnce({
      data: {
        records: [
          {
            id: 'newest',
            visit_id: 'newest',
            record_key: '["H","P","newest"]',
            institute_id: 'H',
            patient_id: 'P',
            name: '新筛选结果',
          },
        ],
        total: 1,
        page: 1,
      },
    })
    mocks.postRaw.mockResolvedValue({
      data: { records: [], qc_summary: { total_records: 1, ready_records: 1 } },
    })
    const records = usePatientRecords('inpatient')
    records.searchText.value = '旧条件'
    const firstRequest = records.fetchData()
    await flushPromises()
    records.searchText.value = '新条件'
    const secondRequest = records.fetchData()

    await secondRequest
    resolveFirst?.({
      data: {
        records: [{ id: 'stale', name: '旧筛选结果' }],
        total: 99,
        page: 1,
        qc_summary: { total_records: 99, ready_records: 99 },
      },
    })
    await firstRequest

    expect(records.allRecords.value.map((item) => item.name)).toEqual(['新筛选结果'])
    expect(records.qcSummary.value).toMatchObject({ totalRecords: 1, readyRecords: 1 })
    expect(records.loading.value).toBe(false)
  })

  it.each(['筛选', '分页'])('忽略%s切换后迟到的旧摘要', async (change) => {
    const oldKey = '["H","P","V1"]'
    const nextKey = '["H","P","V2"]'
    const nextPage = change === '分页' ? 2 : 1
    const list = (recordKey: string, id: string, page: number) => ({
      data: { total: 2, page, records: [{ id, recordKey }] },
    })
    const summary = (recordKey: string, count: number) => ({ data: {
      qc_summary: { total_records: 2, status_counts: { data_gap: count } },
      records: [{ recordKey, latest_qc_summary: { status: 'ready', status_counts: { data_gap: count } } }],
    } })
    let resolveOldPageSummary: (value: ReturnType<typeof summary>) => void = () => {}
    let resolveOldTotalsSummary: (value: ReturnType<typeof summary>) => void = () => {}
    mocks.getRaw
      .mockResolvedValueOnce(list(oldKey, 'V1', 1))
      .mockResolvedValueOnce(list(nextKey, 'V2', nextPage))
    mocks.postRaw
      .mockImplementationOnce(() => new Promise((resolve) => { resolveOldPageSummary = resolve }))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveOldTotalsSummary = resolve }))
      .mockResolvedValue(summary(nextKey, 1))
    const records = usePatientRecords()
    await records.fetchData()
    const oldPageSignal = mocks.postRaw.mock.calls[0][2].signal
    const oldTotalsSignal = mocks.postRaw.mock.calls[1][2].signal
    if (change === '筛选') records.searchText.value = '新条件'
    await records.fetchData(nextPage)
    expect(oldPageSignal.aborted).toBe(true)
    expect(oldTotalsSignal.aborted).toBe(true)
    expect(mocks.postRaw.mock.calls[2][1]).toEqual({
      record_keys: [nextKey],
      include_totals: false,
    })
    expect(mocks.postRaw.mock.calls[3][1]).toEqual({
      record_keys: [],
      include_totals: true,
    })
    resolveOldPageSummary(summary(oldKey, 99))
    resolveOldTotalsSummary(summary(oldKey, 99))
    await flushPromises()
    expect(records.currentPage.value).toBe(nextPage)
    expect(records.qcSummary.value.statusCounts).toEqual({ data_gap: 1 })
    expect(records.allRecords.value[0].latestQcSummary?.statusCounts).toEqual({ data_gap: 1 })
  })
})


describe('独立CDM状态筛选', () => {
  it('固定CDM保留未知状态且拒绝切回旧源', async () => {
    window.history.replaceState({}, '', '/workstation-v5?source_id=independent_cdm')
    mockWorkstationResponse()
    const records = usePatientRecords()
    await records.fetchData()
    expect(records.hospOptions.value.map((option) => option.value)).toContain('unknown')
    records.selectHospFilter('unknown')
    await flushPromises()
    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      expect.objectContaining({
        source_id: 'independent_cdm',
        hospital_status: 'unknown',
        qc_summary_mode: 'deferred',
      }),
      { signal: expect.any(AbortSignal) },
    )
    expect(() => records.selectSource('legacy_pg')).toThrow('普通病历固定读取东华CDM')
    expect(records.sourceId.value).toBe('independent_cdm')
    expect(records.hospOptions.value.map((option) => option.value)).toContain('unknown')
    expect(records.hospFilter.value).toBe('unknown')
  })
})

describe('Batch 2 P0-1..P0-4 regressions', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.history.replaceState({}, '', '/')
    mockWorkstationResponse()
  })

  it('P0-1: tracks committedSearchText and committedDateRange independently from draft inputs', async () => {
    const records = usePatientRecords()
    records.searchText.value = '已提交关键词'
    records.dateRange.value = ['2026-05-01', '2026-05-10']
    await records.fetchData(1)

    expect(records.committedSearchText.value).toBe('已提交关键词')
    expect(records.committedDateRange.value).toEqual(['2026-05-01', '2026-05-10'])

    // Editing draft inputs without submitting must not alter committed snapshot
    records.searchText.value = '未提交草稿'
    records.dateRange.value = ['2026-06-01', '2026-06-30']
    expect(records.committedSearchText.value).toBe('已提交关键词')
    expect(records.committedDateRange.value).toEqual(['2026-05-01', '2026-05-10'])

    // Committing updates the snapshot
    await records.fetchData(1)
    expect(records.committedSearchText.value).toBe('未提交草稿')
    expect(records.committedDateRange.value).toEqual(['2026-06-01', '2026-06-30'])
  })

  it('P0-2: resets inpatientSort when switching hospFilter away from inpatient and prevents leak', async () => {
    const records = usePatientRecords('inpatient')
    records.selectInpatientSort('longest')
    await flushPromises()
    expect(records.inpatientSort.value).toBe('longest')

    mocks.getRaw.mockClear()
    records.selectHospFilter('discharged')
    await flushPromises()

    expect(records.inpatientSort.value).toBe('default')
    const [, params] = mocks.getRaw.mock.calls[0]
    expect(params).toMatchObject({ hospital_status: 'discharged' })
    expect(params).not.toHaveProperty('inpatient_sort')
  })

  it('P0-4: reads initial keyword from URL, hydrates snake_case/camelCase qc summaries, and falls back to window.scrollTo', async () => {
    window.history.replaceState({}, '', '/workstation-v5?keyword=张三')
    const key1 = '["H","P1","V1"]'
    const key2 = '["H","P2","V2"]'
    mocks.getRaw.mockResolvedValueOnce({
      data: {
        records: [
          { id: 'V1', record_key: key1, name: '张三' },
          { id: 'V2', record_key: key2, name: '李四' },
        ],
        total: 2,
        page: 1,
      },
    })
    mocks.postRaw.mockResolvedValueOnce({
      data: {
        qc_summary: { total_records: 2, ready_records: 2, status_counts: { non_compliant: 1 } },
        records: [
          {
            record_key: key1,
            latestQcSummary: { status: 'ready', status_counts: { non_compliant: 1 } },
          },
          {
            recordKey: key2,
            latest_qc_summary: { status: 'ready', status_counts: { data_gap: 2 } },
          },
        ],
      },
    })

    const records = usePatientRecords()
    expect(records.searchText.value).toBe('张三')
    expect(records.committedSearchText.value).toBe('张三')

    await records.fetchData()
    await flushPromises()

    expect(mocks.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      expect.objectContaining({ keyword: '张三' }),
      { signal: expect.any(AbortSignal) },
    )
    expect(records.allRecords.value[0].latestQcSummary?.statusCounts).toEqual({ non_compliant: 1 })
    expect(records.allRecords.value[1].latestQcSummary?.statusCounts).toEqual({ data_gap: 2 })

    const scrollSpy = vi.spyOn(window, 'scrollTo').mockImplementation(() => undefined)
    records.handlePageChange(2)
    await flushPromises()
    expect(scrollSpy).toHaveBeenCalledWith({ top: 0, behavior: 'smooth' })
    scrollSpy.mockRestore()
  })
})
