import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import dayjs from 'dayjs'

import { ApiService } from '@/services/apiService'
import { clinicalSourcesApi } from '@/api/clinicalSources'
import {
  resetClinicalSourceOptionsCache,
  usePatientRecords,
} from '../composables/usePatientRecords'
import {
  buildActiveFilterChips,
  buildWorkstationDatePresets,
  decodeWorkstationSortValue,
  encodeWorkstationSortValue,
} from '../utils/workstationFilterPresentation'
import BatchTablePanel from '../components/workbench/BatchTablePanel.vue'
import WorkstationV4ListView from '../components/WorkstationV4ListView.vue'

describe('病历池筛选与排序（方案 A）', () => {
  beforeEach(() => {
    resetClinicalSourceOptionsCache()
    window.history.replaceState({}, '', '/workstation-v5/worklist')
  })

  afterEach(() => {
    vi.restoreAllMocks()
    window.history.replaceState({}, '', '/workstation-v5/worklist')
  })

  describe('workstationFilterPresentation 工具函数', () => {
    it('排序值编解码与快捷日期预设准确', () => {
      expect(encodeWorkstationSortValue('discharge', 'desc')).toBe('discharge:desc')
      expect(encodeWorkstationSortValue('admission', 'asc')).toBe('admission:asc')
      expect(encodeWorkstationSortValue('default', 'asc')).toBe('default')

      expect(decodeWorkstationSortValue('discharge:desc')).toEqual({
        sortBy: 'discharge',
        sortOrder: 'desc',
      })
      expect(decodeWorkstationSortValue('admission:asc')).toEqual({
        sortBy: 'admission',
        sortOrder: 'asc',
      })
      expect(decodeWorkstationSortValue('invalid')).toEqual({
        sortBy: 'default',
        sortOrder: 'desc',
      })

      const presets = buildWorkstationDatePresets(dayjs('2026-11-15'))
      expect(presets.map((p) => p.label)).toEqual(['今天', '近 7 天', '近 30 天', '本月', '上月'])
      expect(presets[0].value.map((d) => d.format('YYYY-MM-DD'))).toEqual([
        '2026-11-15',
        '2026-11-15',
      ])
      expect(presets[1].value.map((d) => d.format('YYYY-MM-DD'))).toEqual([
        '2026-11-09',
        '2026-11-15',
      ])
      expect(presets[4].value.map((d) => d.format('YYYY-MM-DD'))).toEqual([
        '2026-10-01',
        '2026-10-31',
      ])
    })

    it('已生效条件芯片包含非默认筛选与排序，并在只读科室下锁定科室芯片', () => {
      const chips = buildActiveFilterChips({
        activeDept: '骨科',
        activeDoctor: '张医生',
        keyword: '李四',
        hospFilter: 'discharged',
        dateField: 'discharge',
        dateRange: ['2026-11-01', '2026-11-30'],
        sortBy: 'discharge',
        sortOrder: 'desc',
        readonlyDepartmentMode: true,
      })

      expect(chips.map((c) => c.key)).toEqual(['dept', 'doctor', 'keyword', 'hosp', 'date', 'sort'])
      expect(chips.find((c) => c.key === 'dept')?.removable).toBe(false)
      expect(chips.find((c) => c.key === 'sort')?.label).toContain('出院日期：最新优先')
      expect(chips.find((c) => c.key === 'date')?.label).toBe('出院日期：2026-11-01 ~ 2026-11-30')
    })
  })

  describe('usePatientRecords 排序、日期口径与 URL 回填', () => {
    it('从 URL 回填筛选和排序，切换排序下发 sort_by/sort_order 且复用质控总计', async () => {
      window.history.replaceState(
        {},
        '',
        '/workstation-v5/worklist?department=%E9%AA%A8%E7%A7%91&hospital_status=discharged&date_field=discharge&start_date=2026-11-01&end_date=2026-11-30&sort_by=discharge&sort_order=desc',
      )

      vi.spyOn(clinicalSourcesApi, 'options').mockResolvedValue({
        mode: 'fixed_donghua_cdm',
        default_source: 'independent_cdm',
        sources: [{ id: 'independent_cdm', name: '东华CDM', enabled: true }],
      })

      const rec = {
        id: 'V-1',
        recordKey: '["H1","P1","V-1"]',
        patientName: '测试患者',
        visitId: 'V-1',
        department: '骨科',
      }
      const getRawSpy = vi.spyOn(ApiService, 'getRaw').mockResolvedValue({
        data: {
          records: [rec],
          total: 25,
          page: 1,
          pageSize: 15,
          departments: [{ name: '全部科室', total: 25, warningCount: 0 }],
          doctors: [{ name: '全部主管医师', total: 25 }],
        },
      } as never)
      const postRawSpy = vi.spyOn(ApiService, 'postRaw').mockResolvedValue({
        data: {
          records: [{ recordKey: rec.recordKey, latest_qc_summary: { status: 'not_run' } }],
          qc_summary: {
            total_records: 25,
            ready_records: 10,
            not_run_records: 15,
            technical_error_records: 0,
            status_counts: {},
            running_state: 'idle',
          },
        },
      } as never)

      const state = usePatientRecords()
      expect(state.activeDept.value).toBe('骨科')
      expect(state.hospFilter.value).toBe('discharged')
      expect(state.dateField.value).toBe('discharge')
      expect(state.dateRange.value).toEqual(['2026-11-01', '2026-11-30'])
      expect(state.sortBy.value).toBe('discharge')
      expect(state.sortOrder.value).toBe('desc')

      await state.fetchData(1)
      await flushPromises()

      expect(getRawSpy).toHaveBeenNthCalledWith(
        1,
        '/api/medical-records/workstation',
        expect.objectContaining({
          dept: '骨科',
          hospital_status: 'discharged',
          date_field: 'discharge',
          start_date: '2026-11-01',
          end_date: '2026-11-30',
          sort_by: 'discharge',
          sort_order: 'desc',
        }),
        expect.any(Object),
      )

      // 切换为出院日期正序：列表请求携带新排序，但 qc-summary 复用已加载全集总数（仅发 1 次本页轻量请求）
      postRawSpy.mockClear()
      state.selectSort('discharge', 'asc')
      await flushPromises()

      expect(getRawSpy).toHaveBeenNthCalledWith(
        2,
        '/api/medical-records/workstation',
        expect.objectContaining({
          sort_by: 'discharge',
          sort_order: 'asc',
          page: 1,
        }),
        expect.any(Object),
      )
      expect(postRawSpy).toHaveBeenCalledTimes(1)
      expect(postRawSpy).toHaveBeenNthCalledWith(
        1,
        '/api/medical-records/workstation/qc-summary',
        { record_keys: [rec.recordKey], include_totals: false },
        expect.objectContaining({
          params: expect.not.objectContaining({ sort_by: expect.anything() }),
        }),
      )

      // 已有日期范围时切换口径为 admission 会触发重查
      state.selectDateField('admission')
      await flushPromises()
      expect(getRawSpy).toHaveBeenNthCalledWith(
        3,
        '/api/medical-records/workstation',
        expect.objectContaining({ date_field: 'admission' }),
        expect.any(Object),
      )

      // 重置恢复默认排序与默认日期口径
      state.resetFilters()
      expect(state.sortBy.value).toBe('default')
      expect(state.sortOrder.value).toBe('desc')
      expect(state.dateField.value).toBe('visit')
      expect(state.dateRange.value).toBeNull()
    })
  })

  describe('BatchTablePanel 表头排序与头部下拉联动', () => {
    it('排序下拉与表头排序变更均准确发射 sort-change，不误触发 page-change', async () => {
      const wrapper = mount(BatchTablePanel, {
        props: {
          rows: [],
          selectedRowKeys: [],
          summaryText: '共 20 份',
          currentPage: 2,
          pageSize: 15,
          total: 20,
          recordPoolMode: true,
          sortBy: 'discharge',
          sortOrder: 'desc',
        },
        global: {
          stubs: {
            'a-select': {
              props: ['value'],
              emits: ['update:value'],
              template:
                '<select data-testid="record-pool-sort-select" :value="value" @change="$emit(\'update:value\', $event.target.value)"><slot /></select>',
            },
            'a-select-option': {
              props: ['value'],
              template: '<option :value="value"><slot /></option>',
            },
            'a-button': { template: '<button><slot /></button>' },
            'a-popconfirm': { template: '<div><slot /></div>' },
            'a-table': {
              name: 'ATableStub',
              props: ['columns'],
              emits: ['change'],
              template:
                '<div><button data-testid="trigger-disch-asc" @click="$emit(\'change\', { current: 2, pageSize: 15 }, {}, { columnKey: \'dischargeDate\', order: \'ascend\' })">asc</button><button data-testid="trigger-disch-clear" @click="$emit(\'change\', { current: 2, pageSize: 15 }, {}, { columnKey: \'dischargeDate\', order: null })">clear</button></div>',
            },
            HospitalLoading: true,
          },
        },
      })

      // 校验列定义具备服务端 sorter 与受控 sortOrder
      const tableStub = wrapper.findComponent({ name: 'ATableStub' })
      const cols = tableStub.props('columns') as Array<{
        key: string
        sorter?: boolean
        sortOrder?: string | null
      }>
      expect(cols.find((c) => c.key === 'dischargeDate')).toMatchObject({
        sorter: true,
        sortOrder: 'descend',
      })
      expect(cols.find((c) => c.key === 'admissionDate')).toMatchObject({
        sorter: true,
        sortOrder: null,
      })

      // 头部下拉切换
      await wrapper.get('[data-testid="record-pool-sort-select"]').setValue('admission:asc')
      expect(wrapper.emitted('sort-change')?.[0]).toEqual(['admission', 'asc'])

      // 表头点击切换正序 / 清除排序，均不发射 page-change
      await wrapper.get('[data-testid="trigger-disch-asc"]').trigger('click')
      expect(wrapper.emitted('sort-change')?.[1]).toEqual(['discharge', 'asc'])

      await wrapper.get('[data-testid="trigger-disch-clear"]').trigger('click')
      expect(wrapper.emitted('sort-change')?.[2]).toEqual(['default', 'desc'])
      expect(wrapper.emitted('page-change')).toBeUndefined()
    })
  })

  describe('WorkstationV4ListView 日期口径下拉与生效条件芯片', () => {
    it('支持切换日期口径与单击清除筛选芯片', async () => {
      const wrapper = mount(WorkstationV4ListView, {
        props: {
          activePriorityGroup: 'all',
          priorityGroups: [],
          priorityCardsFiltered: [],
          isStageQueueMode: false,
          searchText: '',
          committedSearchText: '张三',
          dateRange: ['2026-11-01', '2026-11-30'],
          committedDateRange: ['2026-11-01', '2026-11-30'],
          dateField: 'visit',
          departmentSelectOptions: [{ name: '全部科室', total: 10, warningCount: 0 }],
          doctorSelectOptions: [{ name: '全部主管医师', total: 10 }],
          quickDepartments: [],
          activeDept: '骨科',
          activeDoctor: '全部主管医师',
          hospFilter: 'discharged',
          hospOptions: [{ value: 'all', label: '全部病历' }],
          syncScope: 'all',
          inpatientSort: 'default',
          sortBy: 'discharge',
          sortOrder: 'desc',
          hospitalizationStatusVerifying: false,
          workbenchRows: [],
          selectedWorkbenchKeys: [],
          tableSummaryText: '共 10 份',
          displayLoading: false,
          batchActionLoading: false,
          stageMeta: { batchActionText: '质控', singleActionText: '查看' },
          currentStageFilter: '',
          listRecords: [],
          stageEmptyText: '暂无数据',
          displayServerTotalPages: 1,
          currentPage: 1,
          pageSize: 15,
          displayServerTotal: 10,
          qcScopeTotal: 10,
          qcSummaryState: 'ready',
          loadError: false,
        },
        global: {
          stubs: {
            'a-input': true,
            'a-button': { template: '<button><slot /></button>' },
            'a-range-picker': true,
            'a-segmented': true,
            'a-select': {
              props: ['value'],
              emits: ['update:value'],
              template:
                '<select v-bind="$attrs" :value="value" @change="$emit(\'update:value\', $event.target.value)"><slot /></select>',
            },
            'a-select-option': {
              props: ['value'],
              template: '<option :value="value"><slot /></option>',
            },
            BatchTablePanel: true,
            RecordPoolQcTaskHistory: true,
            RecordPoolQcTaskStatusBar: true,
            AnalyticsDrilldownBar: true,
            RecordPoolPreviewPanel: true,
            FrontpageTenderValidationDrawer: true,
          },
        },
      })

      await wrapper.get('[data-testid="record-pool-date-field-select"]').setValue('discharge')
      expect(wrapper.emitted('select-date-field')).toEqual([['discharge']])

      expect(wrapper.find('[data-testid="record-pool-filter-chips"]').exists()).toBe(true)
      await wrapper.get('[data-testid="filter-chip-remove-sort"]').trigger('click')
      expect(wrapper.emitted('remove-filter-chip')).toEqual([['sort']])
    })
  })
})
