import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'

const mocks = vi.hoisted(() => ({
  getRaw: vi.fn(),
  options: vi.fn(),
  configuration: vi.fn(),
  save: vi.fn(),
  check: vi.fn(),
}))
vi.mock('@/services/apiService', () => ({ ApiService: { getRaw: mocks.getRaw } }))
vi.mock('@/api/clinicalSources', () => ({ clinicalSourcesApi: mocks }))
import ClinicalSourceSettingsPanel from '@/views/workstation-v4/components/system-config/ClinicalSourceSettingsPanel.vue'
import { usePatientRecords } from '@/views/workstation-v4/composables/usePatientRecords'
import { clinicalSourceForRequest, resetClinicalSourceMode, setClinicalSourceMode } from '@/utils/clinical-source'

const settings = () => ({
  version: 0,
  default_source: 'legacy_pg',
  legacy_name: '原有数据源',
  legacy_enabled: true,
  cdm: {
    name: '服务器CDM',
    enabled: true,
    host: '127.0.0.1',
    port: 5432,
    database: 'synthetic_cdm',
    username: 'reader',
  },
})

beforeEach(() => {
  vi.clearAllMocks()
  window.history.replaceState({}, '', '/workstation-v5/records/running')
  mocks.options.mockResolvedValue({
    default_source: 'independent_cdm',
    sources: [
      { id: 'legacy_pg', name: '原有数据源', enabled: true },
      { id: 'independent_cdm', name: '服务器CDM', enabled: true },
    ],
  })
  mocks.getRaw.mockResolvedValue({
    data: {
      records: [{ institute_id: 'I', patient_id: 'P', visit_id: 'V', name: '合成新源' }],
      total: 1,
    },
  })
  mocks.configuration.mockResolvedValue(settings())
  mocks.save.mockImplementation(async (value) => ({ ...value, version: 1 }))
  mocks.check.mockResolvedValue({ connected: true, read_only: true, ok: true, dependencies: [], publication_ready: null })
})

describe('固定东华普通来源与材料页面隔离', () => {
  it('仅对 MDT 准备、生成、审核、导出合同内的方法与路径透传来源', () => {
    const path = '/api/v1/mdt-materials/prepare'
    expect(clinicalSourceForRequest(path)).toBe('independent_cdm')
    expect(clinicalSourceForRequest(path, 'POST')).toBeUndefined()
    expect(clinicalSourceForRequest(path + '/other')).toBeUndefined()
    expect(clinicalSourceForRequest(path + '?job_id=1')).toBeUndefined()
    const root = '/api/v1/mdt-materials'
    for (const suffix of ['', '/jobs/JOB-1', '/M-1']) {
      expect(clinicalSourceForRequest(root + suffix)).toBe('independent_cdm')
    }
    expect(clinicalSourceForRequest(root, 'post')).toBe('independent_cdm')
    expect(clinicalSourceForRequest(root + '/suggestions', 'POST')).toBe('independent_cdm')
    expect(clinicalSourceForRequest(root + '/suggestions')).toBeUndefined()
    expect(clinicalSourceForRequest(root + '/M-1/export/other')).toBeUndefined()
    for (const [suffix, method] of [
      ['evidence?fact_ids=F1,F2', 'GET'],
      ['replay-comparison', 'GET'],
      ['export?format=pdf&revision=2&with_ai_appendix=false', 'GET'],
      ['blocks/is-1-conflict', 'PATCH'],
      ['alerts/acknowledge', 'POST'],
      ['review', 'POST'],
      ['archive', 'POST'],
    ]) {
      const url = root + '/M-1/' + suffix
      expect(clinicalSourceForRequest(url, method)).toBe('independent_cdm')
      expect(clinicalSourceForRequest(url, method === 'GET' ? 'POST' : 'GET')).toBeUndefined()
    }
    try {
      setClinicalSourceMode('legacy_compat', 'legacy_pg')
      expect(clinicalSourceForRequest(path)).toBe('legacy_pg')
      expect(clinicalSourceForRequest(root + '/M-1/export')).toBe('legacy_pg')
      window.history.replaceState({}, '', '/workstation-v5/records/running?source_id=independent_cdm')
      expect(clinicalSourceForRequest(path)).toBe('independent_cdm')
    } finally {
      resetClinicalSourceMode()
    }
  })

  it('旧选择不能切回原源，普通列表保留东华身份', async () => {
    const records = usePatientRecords('inpatient')
    await records.fetchData()
    expect(records.sourceId.value).toBe('independent_cdm')
    expect(() => records.selectSource('legacy_pg')).toThrow('普通病历固定读取东华CDM')
    expect(mocks.getRaw.mock.lastCall?.[1]).toMatchObject({ source_id: 'independent_cdm', hospital_status: 'inpatient' })
    expect(records.allRecords.value[0]?.sourceId).toBe('independent_cdm')
    expect(mocks.options).toHaveBeenCalledTimes(1)
  })

  it('数据源失联或未启用不能显示上一来源结果或默默切回旧源', async () => {
    const records = usePatientRecords()
    await records.fetchData()
    mocks.getRaw.mockRejectedValueOnce(new Error('fixed source unavailable'))
    await records.fetchData()
    expect(records.loadError.value).toBe(true)
    expect(records.allRecords.value).toEqual([])
    mocks.options.mockRejectedValueOnce(new Error('fixed settings unavailable'))
    const next = usePatientRecords()
    const calls = mocks.getRaw.mock.calls.length
    await next.fetchData()
    expect(next.loadError.value).toBe(true)
    expect(mocks.getRaw).toHaveBeenCalledTimes(calls)
  })

  it('按页签URL归属请求，客户材料由后端登记决定，管理API不携带来源', () => {
    window.history.replaceState({}, '', '/workstation-v5/records/final?source_id=independent_cdm')
    expect(clinicalSourceForRequest('/api/v1/emr/V/documents')).toBe('independent_cdm')
    expect(clinicalSourceForRequest('/api/medical-records/workstation')).toBe('independent_cdm')
    expect(clinicalSourceForRequest('/api/v1/clinical-sources')).toBeUndefined()
    window.history.replaceState(
      {},
      '',
      '/workstation-v5/customer-sample-validation?source_id=independent_cdm',
    )
    expect(clinicalSourceForRequest('/api/v1/emr/V/documents')).toBeUndefined()
  })

  it('设置读取和保存不探测，只有点击只读检查才连接', async () => {
    const wrapper = mount(ClinicalSourceSettingsPanel)
    await flushPromises()
    expect(mocks.check).not.toHaveBeenCalled()
    expect(wrapper.find('input[type=password]').exists()).toBe(false)
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(mocks.save).toHaveBeenCalledTimes(1)
    expect(mocks.check).not.toHaveBeenCalled()
    const button = wrapper.findAll('button').find((item) => item.text() === '只读检查 CDM')
    await button?.trigger('click')
    await flushPromises()
    expect(mocks.check).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('未保存配置')
    wrapper.unmount()
  })
})


it('某张规则表无权限时不报告预检成功，也不保存或启用配置', async () => {
  mocks.check.mockResolvedValueOnce({ connected: true, read_only: true, ok: false,
    dependencies: [{ table: 'bloodtrans_record', required: true, status: 'select_denied', missing_columns: [] }],
  })
  const wrapper = mount(ClinicalSourceSettingsPanel)
  await flushPromises()
  const button = wrapper.findAll('button').find((item) => item.text() === '只读检查 CDM')
  await button?.trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('bloodtrans_record (select_denied)')
  expect(wrapper.text()).not.toContain('只读检查通过')
  expect(mocks.save).not.toHaveBeenCalled()
  wrapper.unmount()
})

it('兼容模式保存保留 default_source 与 legacy_enabled，并准确展示 publication_ready 状态', async () => {
  const wrapper = mount(ClinicalSourceSettingsPanel)
  await flushPromises()
  await wrapper.find('form').trigger('submit')
  await flushPromises()
  expect(mocks.save).toHaveBeenCalledWith(
    expect.objectContaining({
      default_source: 'legacy_pg',
      legacy_enabled: true,
    }),
    expect.objectContaining({ signal: expect.any(AbortSignal) }),
  )

  mocks.check.mockResolvedValueOnce({
    connected: true,
    read_only: true,
    ok: true,
    dependencies: [],
    publication_ready: true,
  })
  const checkBtn = wrapper.findAll('button').find((item) => item.text() === '只读检查 CDM')
  await checkBtn?.trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('同步发布已就绪')

  mocks.check.mockResolvedValueOnce({
    connected: true,
    read_only: true,
    ok: true,
    dependencies: [],
    publication_ready: false,
  })
  await checkBtn?.trigger('click')
  await flushPromises()
  expect(wrapper.text()).toContain('同步发布尚未就绪')
  wrapper.unmount()
})

it('映射已知后端安全错误码为明确中文提示，并在卸载时中止在途请求', async () => {
  let capturedLoadSignal: AbortSignal | undefined
  mocks.configuration.mockImplementationOnce((opts?: { signal?: AbortSignal }) => {
    capturedLoadSignal = opts?.signal
    return new Promise(() => {})
  })
  const pendingWrapper = mount(ClinicalSourceSettingsPanel)
  expect(capturedLoadSignal).toBeInstanceOf(AbortSignal)
  expect(capturedLoadSignal?.aborted).toBe(false)
  pendingWrapper.unmount()
  expect(capturedLoadSignal?.aborted).toBe(true)

  const wrapper = mount(ClinicalSourceSettingsPanel)
  await flushPromises()

  mocks.save.mockRejectedValueOnce({
    response: { status: 503, data: { error: 'clinical_source_credentials_unavailable' } },
  })
  await wrapper.find('form').trigger('submit')
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('CDM_PGPASSFILE')

  mocks.save.mockRejectedValueOnce({
    response: { status: 422, data: { error: 'clinical_source_host_not_allowed' } },
  })
  await wrapper.find('form').trigger('submit')
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('允许列表')

  mocks.save.mockRejectedValueOnce({
    response: { status: 422, data: { error: 'at_least_one_clinical_source_required' } },
  })
  await wrapper.find('form').trigger('submit')
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('至少需要保留一个已启用的临床数据源')

  mocks.save.mockRejectedValueOnce({
    response: { status: 409, data: { error: 'clinical_source_configuration_changed' } },
  })
  await wrapper.find('form').trigger('submit')
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('版本冲突')

  mocks.check.mockRejectedValueOnce({
    response: { status: 422, data: { detail: 'clinical_source_host_not_allowed' } },
  })
  const checkBtn = wrapper.findAll('button').find((item) => item.text() === '只读检查 CDM')
  await checkBtn?.trigger('click')
  await flushPromises()
  expect(wrapper.get('[role="alert"]').text()).toContain('允许列表')
  wrapper.unmount()
})
