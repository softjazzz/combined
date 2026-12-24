import { reactive } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  buildDoctorWorkstationLocation,
  buildSanitizedWorkstationQuery,
  hasLegacyPatientQueryParams,
  sanitizeWorkstationReturnPath,
} from '../utils/doctorWorkstationRoute'
import PatientDoctorWorkstationView from '../PatientDoctorWorkstationView.vue'

const post = vi.hoisted(() => vi.fn())
const put = vi.hoisted(() => vi.fn())
const loadCurrentMedicalRecord = vi.hoisted(() => vi.fn())
const mockRoute = vi.hoisted(() => ({
  query: {} as Record<string, string>,
  fullPath: '/workstation-v5/patient-workstation',
}))
const mockRouter = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  back: vi.fn(),
}))

vi.mock('@/services/apiService', () => ({ apiClient: { post, put } }))
vi.mock('@/services/current-medical-record', () => ({
  loadCurrentMedicalRecord,
}))
vi.mock('vue-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vue-router')>()
  return {
    ...actual,
    useRoute: () => reactiveRoute,
    useRouter: () => mockRouter,
  }
})

const reactiveRoute = reactive(mockRoute)

const stubs = {
  Modal: { template: '<div />' },
  Drawer: { template: '<div />' },
  HospitalLoading: { template: '<div data-testid="loading-stub" />' },
  QCRecordCompareWorkbench: { template: '<div data-testid="docs-workbench-stub" />' },
  WardRoundPanel: { template: '<div data-testid="ward-round-stub" />' },
  PatientPanoramaPanel: { template: '<div data-testid="panorama-stub" />' },
  MdtWorkstationTab: {
    name: 'MdtWorkstationTab',
    props: ['identity', 'caseKey', 'active'],
    emits: ['status-change'],
    template: '<div data-testid="mdt-tab-stub" :data-visit="identity.visit_id" :data-case-key="caseKey" />',
  },
}

function makeAuthorizedDraft(opts: {
  institute_id: string
  patient_id: string
  visit_id: string
  name: string
  sex?: string
  age?: string
  department?: string
  admission?: string
  discharge?: string
  stay_days?: number | null
  can_review?: boolean
  entry_text?: string
}) {
  const admission = opts.admission ?? '2026-03-01 09:00:00'
  const discharge = opts.discharge ?? '2026-03-06 11:00:00'
  const department = opts.department ?? '呼吸内科'
  const mode = discharge ? 'replay' : 'inpatient'
  return {
    mode,
    admission,
    discharge,
    discharge_source: discharge ? '住院登记' : '',
    deadline: discharge ? '2026-03-07 11:00:00' : '',
    reminders: [],
    department,
    notice: 'AI 辅助生成，仅供参考',
    oncology: false,
    method: 'offline',
    can_review: opts.can_review ?? true,
    version: `ver-${opts.visit_id}`,
    warnings: [],
    blockers: [],
    patient_identity: {
      institute_id: opts.institute_id,
      patient_id: opts.patient_id,
      visit_id: opts.visit_id,
      name: opts.name,
      sex: opts.sex ?? '',
      age: opts.age ?? '',
      department,
      admission,
      discharge,
      stay_days: opts.stay_days !== undefined ? opts.stay_days : discharge ? 5 : null,
      mode,
      hospitalization_status: mode === 'replay' ? 'discharged' : 'inpatient',
      source: 'authorized_material',
    },
    verification: {
      prescription: 'available',
      opinions: [],
      diagnoses: [],
      warnings: [],
      event_timeline: [],
      document_index: [],
    },
    fields: [
      {
        key: 'admission_dx',
        title: '入院诊断',
        text: '肺炎',
        locked: true,
        source: '诊断登记',
        evidence: [],
      },
      {
        key: 'discharge_dx',
        title: '出院诊断',
        text: '肺炎',
        locked: true,
        source: '诊断登记',
        evidence: [],
      },
      {
        key: 'medication',
        title: '出院带药',
        text: '阿莫西林',
        locked: true,
        source: '有效处方',
        evidence: [],
      },
      {
        key: 'entry',
        title: '入院情况',
        text: opts.entry_text ?? `${opts.name}本次入院正文`,
        locked: false,
        source: '',
        evidence: [],
      },
      {
        key: 'course',
        title: '诊疗经过',
        text: `${opts.visit_id}诊疗经过`,
        locked: false,
        source: '',
        evidence: [],
      },
      {
        key: 'condition',
        title: '出院情况',
        text: '好转出院',
        locked: false,
        source: '',
        evidence: [],
      },
      {
        key: 'advice',
        title: '出院医嘱',
        text: '门诊复诊',
        locked: false,
        source: '',
        evidence: [],
      },
    ],
  }
}

describe('AI 医生工作台患者身份一致性永久回归（PR #235）', () => {
  beforeEach(() => {
    post.mockReset()
    put.mockReset()
    loadCurrentMedicalRecord.mockReset()
    loadCurrentMedicalRecord.mockResolvedValue({ success: true, data: { documents: [] } })
    mockRouter.push.mockReset()
    mockRouter.replace.mockReset()
    mockRouter.back.mockReset()
    reactiveRoute.query = {}
  })

  it('doctorWorkstationRoute 严格移除患者展示参数并清洗嵌套 from', () => {
    const loc = buildDoctorWorkstationLocation({
      instituteId: 'INST-1',
      patientId: 'PAT-1',
      visitId: 'VIS-1',
      tab: 'discharge',
      from: '/workstation-v5/records/final?page=2&name=LEAKED&sex=男&age=60&department=心内科&admission=2026-01-01&from=/nested',
    }) as { name: string; query: Record<string, string> }

    expect(loc.name).toBe('WorkstationV5PatientWorkstation')
    expect(Object.keys(loc.query).sort()).toEqual([
      'from',
      'institute_id',
      'patient_id',
      'tab',
      'visit_id',
    ])
    expect(loc.query.from).toBe('/workstation-v5/records/final?page=2')
    expect(
      sanitizeWorkstationReturnPath('/workstation-v5/patient-workstation?institute_id=A'),
    ).toBe('')
    expect(sanitizeWorkstationReturnPath('//evil.example.com/steal')).toBe('')

    const legacy = {
      institute_id: 'INST-1',
      patient_id: 'PAT-1',
      visit_id: 'VIS-1',
      name: 'OTHER_PERSON',
      sex: '女',
      age: '99',
      department: 'OTHER_DEPT',
      admission: '2001-01-01',
      discharge: '2001-01-02',
    }
    expect(hasLegacyPatientQueryParams(legacy)).toBe(true)
    expect(buildSanitizedWorkstationQuery(legacy)).toEqual({
      institute_id: 'INST-1',
      patient_id: 'PAT-1',
      visit_id: 'VIS-1',
    })
  })

  it('URL 篡改姓名、性别、年龄、科室与入出院日期时，顶部栏与 A4 病历纸均严格显示服务端权威身份并清理地址栏', async () => {
    reactiveRoute.query = {
      institute_id: 'INST-1',
      patient_id: 'PAT-1',
      visit_id: 'VIS-2001',
      name: 'OTHER_PERSON',
      sex: '女',
      age: '99',
      department: 'OTHER_DEPT',
      admission: '2001-01-01',
      discharge: '2001-01-05',
    }
    const authDraft = makeAuthorizedDraft({
      institute_id: 'INST-1',
      patient_id: 'PAT-1',
      visit_id: 'VIS-2001',
      name: '授权真实患者',
      sex: '男',
      age: '58岁',
      department: '呼吸内科',
      admission: '2026-03-01 09:00:00',
      discharge: '2026-03-06 11:00:00',
      stay_days: 5,
    })
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          exists: true,
          draft_revision: 1,
          material_version: authDraft.version,
          values: Object.fromEntries(authDraft.fields.map((f) => [f.key, f.text])),
          patient_identity: authDraft.patient_identity,
          prepared: authDraft,
        },
      },
    })

    const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()

    expect(mockRouter.replace).toHaveBeenCalledWith({
      name: 'WorkstationV5PatientWorkstation',
      query: { institute_id: 'INST-1', patient_id: 'PAT-1', visit_id: 'VIS-2001' },
    })
    const fullText = wrapper.text()
    expect(fullText).not.toContain('OTHER_PERSON')
    expect(fullText).not.toContain('OTHER_DEPT')
    expect(fullText).not.toContain('2001-01-01')
    expect(fullText).not.toContain('99岁')

    expect(wrapper.get('[data-testid="patient-bar-name"]').text()).toBe('授权真实患者')
    expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain(
      '男 · 58岁 · 呼吸内科 · 就诊标识 VIS-2001',
    )
    expect(wrapper.get('[data-testid="patient-bar-dates"]').text()).toContain('03-01 09:00')
    expect(wrapper.get('[data-testid="patient-bar-dates"]').text()).toContain('5 天')

    const paperMeta = wrapper.get('[data-testid="paper-patient-meta"]').text()
    expect(paperMeta).toContain('授权真实患者')
    expect(paperMeta).toContain('男')
    expect(paperMeta).toContain('58岁')
    expect(paperMeta).toContain('呼吸内科')
    expect(paperMeta).toContain('2026-03-01')
    expect(paperMeta).toContain('5天')
    wrapper.unmount()
  })

  it('服务端返回三键冲突或无权限时强制阻断工作台操作，不泄露且不回退 URL 伪造信息', async () => {
    reactiveRoute.query = {
      institute_id: 'INST-1',
      patient_id: 'PAT-1',
      visit_id: 'VIS-2001',
      name: 'SPOOFED_NAME',
    }
    const mismatched = makeAuthorizedDraft({
      institute_id: 'INST-1',
      patient_id: 'PAT-OTHER',
      visit_id: 'VIS-9999',
      name: '串病例患者',
    })
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          exists: false,
          draft_revision: 0,
          patient_identity: mismatched.patient_identity,
          prepared: mismatched,
        },
      },
    })

    const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()

    expect(wrapper.find('[data-testid="workstation-identity-blocked"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="discharge-paper"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('SPOOFED_NAME')
    expect(wrapper.text()).not.toContain('串病例患者')
    wrapper.unmount()

    // 403 无权限场景
    post.mockReset()
    post.mockRejectedValueOnce({
      response: { status: 403, data: { detail: '无权访问该院区病历' } },
    })
    post.mockRejectedValueOnce({
      response: { status: 403, data: { detail: '无权访问该院区病历' } },
    })
    const wrapper403 = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()
    expect(wrapper403.find('[data-testid="workstation-identity-blocked"]').exists()).toBe(true)
    expect(wrapper403.text()).toContain('无权访问当前病例')
    expect(wrapper403.text()).not.toContain('SPOOFED_NAME')
    wrapper403.unmount()
  })

  it('患者 A 快速切换至患者 B 且 A 请求迟到返回时，立即清空旧状态并丢弃迟到响应', async () => {
    let resolveA!: (v: unknown) => void
    post.mockImplementationOnce(
      () =>
        new Promise((r) => {
          resolveA = r
        }),
    )

    reactiveRoute.query = { institute_id: 'INST-1', patient_id: 'PAT-A', visit_id: 'VIS-A1' }
    const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()
    expect(wrapper.get('[data-testid="patient-bar-name"]').text()).toBe('正在核验身份…')

    const draftB = makeAuthorizedDraft({
      institute_id: 'INST-1',
      patient_id: 'PAT-B',
      visit_id: 'VIS-B1',
      name: '患者乙',
      department: '心血管内科',
      entry_text: '患者乙真实正文',
    })
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          exists: true,
          draft_revision: 1,
          material_version: draftB.version,
          values: Object.fromEntries(draftB.fields.map((f) => [f.key, f.text])),
          patient_identity: draftB.patient_identity,
          prepared: draftB,
        },
      },
    })

    // 立即切换至患者 B
    reactiveRoute.query = { institute_id: 'INST-1', patient_id: 'PAT-B', visit_id: 'VIS-B1' }
    await flushPromises()
    expect(wrapper.get('[data-testid="patient-bar-name"]').text()).toBe('患者乙')

    // 此时患者 A 的迟到响应才到达，必须被严格丢弃
    const draftA = makeAuthorizedDraft({
      institute_id: 'INST-1',
      patient_id: 'PAT-A',
      visit_id: 'VIS-A1',
      name: '迟到患者甲',
      department: '骨科',
      entry_text: '患者甲旧正文',
    })
    resolveA({
      data: {
        success: true,
        data: {
          exists: true,
          draft_revision: 1,
          material_version: draftA.version,
          values: Object.fromEntries(draftA.fields.map((f) => [f.key, f.text])),
          patient_identity: draftA.patient_identity,
          prepared: draftA,
        },
      },
    })
    await flushPromises()

    expect(wrapper.get('[data-testid="patient-bar-name"]').text()).toBe('患者乙')
    expect(wrapper.text()).not.toContain('迟到患者甲')
    expect(wrapper.text()).not.toContain('患者甲旧正文')
    expect((wrapper.get('[aria-label="入院情况"]').element as HTMLTextAreaElement).value).toBe(
      '患者乙真实正文',
    )
    wrapper.unmount()
  })

  it('授权身份加载失败或部分字段为空时安全降级，不使用 URL 伪造展示', async () => {
    reactiveRoute.query = {
      institute_id: 'INST-1',
      patient_id: 'PAT-PARTIAL',
      visit_id: 'VIS-P1',
      name: 'URL_FAKE_NAME',
      department: 'URL_FAKE_DEPT',
    }
    const partialDraft = makeAuthorizedDraft({
      institute_id: 'INST-1',
      patient_id: 'PAT-PARTIAL',
      visit_id: 'VIS-P1',
      name: '',
      sex: '',
      age: '',
      department: '',
      discharge: '',
      stay_days: null,
    })
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          exists: true,
          draft_revision: 1,
          material_version: partialDraft.version,
          values: Object.fromEntries(partialDraft.fields.map((f) => [f.key, f.text])),
          patient_identity: partialDraft.patient_identity,
          prepared: partialDraft,
        },
      },
    })

    const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()
    expect(wrapper.get('[data-testid="patient-bar-name"]').text()).toBe('未提供姓名')
    expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain('未提供科室')
    expect(wrapper.get('[data-testid="paper-meta-name"]').text()).toContain('未提供')
    expect(wrapper.text()).not.toContain('URL_FAKE_NAME')
    expect(wrapper.text()).not.toContain('URL_FAKE_DEPT')
    wrapper.unmount()
  })

  it('V1.5 MDT 页签：保留 tab=mdt 清洗、仅身份核验通过后挂载，切换患者或灰度关闭时安全隔离与回退', async () => {
    const cleanMdt = buildSanitizedWorkstationQuery({
      institute_id: 'INST-1',
      patient_id: 'PAT-1',
      visit_id: 'VIS-M1',
      tab: 'mdt',
      name: 'SPOOFED_MDT',
    })
    expect(cleanMdt).toEqual({
      institute_id: 'INST-1',
      patient_id: 'PAT-1',
      visit_id: 'VIS-M1',
      tab: 'mdt',
    })

    // 1. 进入 ?tab=mdt 时，在身份未核验完成前绝不提前挂载 MdtWorkstationTab
    let resolveDraft!: (v: unknown) => void
    post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveDraft = resolve
        }),
    )
    reactiveRoute.query = {
      institute_id: 'INST-1',
      patient_id: 'PAT-1',
      visit_id: 'VIS-M1',
      tab: 'mdt',
    }
    const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()
    expect(wrapper.find('[data-testid="mdt-tab-stub"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="workstation-subtab-waiting"]').exists()).toBe(true)

    // 2. 身份核验通过后自动挂载 MDT 页签
    const draftM1 = makeAuthorizedDraft({
      institute_id: 'INST-1',
      patient_id: 'PAT-1',
      visit_id: 'VIS-M1',
      name: '授权患者M1',
    })
    resolveDraft({
      data: {
        success: true,
        data: {
          exists: true,
          draft_revision: 1,
          material_version: draftM1.version,
          values: Object.fromEntries(draftM1.fields.map((f) => [f.key, f.text])),
          patient_identity: draftM1.patient_identity,
          prepared: draftM1,
        },
      },
    })
    await flushPromises()
    expect(wrapper.get('[data-testid="mdt-tab-stub"]').attributes('data-visit')).toBe('VIS-M1')

    // 3. 当 MDT 灰度关闭（available: false）时隐藏 MDT 页签并安全回退至出院记录页签
    wrapper.findComponent({ name: 'MdtWorkstationTab' }).vm.$emit('status-change', {
      caseKey: wrapper.get('[data-testid="mdt-tab-stub"]').attributes('data-case-key'),
      available: false,
      badge: null,
      refreshing: false,
    })
    await flushPromises()
    expect(wrapper.find('[data-testid="docbar-tab-mdt"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="docbar-tab-discharge"]').classes()).toContain('is-active')
    wrapper.unmount()
  })
})
