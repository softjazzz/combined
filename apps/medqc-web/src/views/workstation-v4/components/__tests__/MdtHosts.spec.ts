import { enableAutoUnmount, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { PanoramaSkeletonData } from '@/services/patient-panorama-service'
import type { PatientRecord } from '../../types'
import QCRecordCompareWorkbench from '../../semantic-rules/components/QCRecordCompareWorkbench.vue'
import CurrentMedicalRecordDrawer from '../CurrentMedicalRecordDrawer.vue'
import MdtSetupModal from '../MdtSetupModal.vue'
import WorkstationV4DetailView from '../WorkstationV4DetailView.vue'

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('@/services/apiService', () => ({ apiClient: { get, post } }))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => ({ userRoles: ['doctor'] }) }))
vi.mock('../FrontpageSheet.vue', () => ({ default: { template: '<div />' } }))
vi.mock('@/services/current-medical-record', () => ({
  loadCurrentMedicalRecord: async () => ({ success: true, data: { documents: [] } }),
}))

const identity = { instituteId: 'SYN-I01', patientId: 'SYN-P01', visitId: 'MDT-S01' }
const record: PatientRecord = {
  ...identity,
  id: 'synthetic',
  bedNo: '',
  name: '合成病例',
  sex: '',
  age: 56,
  insurance: '',
  department: '心血管内科',
  admissionDate: '2026-08-01',
  dischargeDate: '2026-08-10',
  days: 9,
  diagnosis: '',
  diagnosisCode: '',
  doctor: '',
  status: 'pending',
}
const skeleton: PanoramaSkeletonData = {
  schema_version: 'patient-panorama-v1',
  case_ref: {
    institute_id: identity.instituteId,
    patient_id: identity.patientId,
    visit_id: identity.visitId,
  },
  can_prepare_mdt: true,
  header: {
    department: record.department,
    admission_date: record.admissionDate,
    discharge_date: record.dischargeDate,
    hospitalization_days: record.days,
    hospitalization_status: 'discharged',
    document_count: 0,
    key_event_count: 0,
    confirmed_defect_count: null,
  },
  content_hash: 'synthetic',
  summary_status: 'pending',
  can_force_refresh: false,
  days: [],
  deterministic_diagnoses: [],
  qc_summary: null,
  ai_summary: null,
}

function hostOptions() {
  return {
    shallow: true,
    global: {
      plugins: [createPinia()],
      stubs: {
        PatientPanoramaPanel: false,
        ADrawer: { template: '<div><slot name="title"/><slot/></div>' },
      },
    },
  }
}

async function checkMdt(wrapper: VueWrapper) {
  await flushPromises()
  expect(get).toHaveBeenCalledWith(
    '/api/v1/patient-panorama/MDT-S01/skeleton',
    expect.objectContaining({ params: { institute_id: 'SYN-I01', patient_id: 'SYN-P01' } }),
  )
  await wrapper.get('[data-testid="mdt-prepare"]').trigger('click')
  const modal = wrapper.getComponent(MdtSetupModal)
  expect(modal.props('open')).toBe(true)
  expect(modal.props('caseRef')).toEqual(skeleton.case_ref)
  expect(post).not.toHaveBeenCalled()
}

enableAutoUnmount(afterEach)
describe('授权医生从速读进入 MDT，无须先生成摘要', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    get.mockResolvedValue({ status: 200, data: { success: true, data: skeleton } })
  })

  it('病历详情通过受控页签切换至速读', async () => {
    const wrapper = mount(WorkstationV4DetailView, {
      ...hostOptions(),
      props: {
        selectedRecord: record,
        detailMainTab: 'records',
        currentRecordIndex: 0,
        filteredRecordsLength: 1,
        frontpageGenerating: false,
        hasDraft: false,
        canGenerateFrontpage: false,
        frontpageDisabledReason: '',
        documentsList: [],
        documentsTree: [],
        documentsLoading: false,
        settlementQcFailed: 0,
      },
    })
    await wrapper.get('[data-testid="detail-tab-panorama"]').trigger('click')
    expect(wrapper.emitted('update:detailMainTab')).toEqual([['panorama']])
    await wrapper.setProps({ detailMainTab: 'panorama' })
    await checkMdt(wrapper)
  })

  it('当前病历抽屉从标题栏切换至速读', async () => {
    const wrapper = mount(CurrentMedicalRecordDrawer, { ...hostOptions(), props: { record } })
    await wrapper.get('[data-testid="drawer-tab-panorama"]').trigger('click')
    await checkMdt(wrapper)
  })

  it('质控对比工作台从内置工具栏切换至速读', async () => {
    const wrapper = mount(QCRecordCompareWorkbench, {
      ...hostOptions(),
      props: { ...identity, issues: [], providedDocuments: [], feedbackAvailable: false },
    })
    await wrapper.get('[data-testid="workbench-tab-panorama"]').trigger('click')
    await checkMdt(wrapper)
  })
})
