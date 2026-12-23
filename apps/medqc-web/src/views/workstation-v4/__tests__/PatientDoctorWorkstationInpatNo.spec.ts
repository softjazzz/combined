import { reactive } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import PatientDoctorWorkstationView from '../PatientDoctorWorkstationView.vue'
import DischargePaper from '../components/discharge-workstation/DischargePaper.vue'
import { resolveAdmissionIdentifierDisplay } from '../utils/patientAdmissionIdentifier'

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
}

function makeAuthorizedDraft(opts: {
  institute_id: string
  patient_id: string
  visit_id: string
  name: string
  inpat_no?: string | null
  includeInpatNoKey?: boolean
  sex?: string
  age?: string
  department?: string
  admission?: string
  discharge?: string
  stay_days?: number | null
}) {
  const admission = opts.admission ?? '2026-03-01 09:00:00'
  const discharge = opts.discharge ?? '2026-03-06 11:00:00'
  const department = opts.department ?? '呼吸与危重症医学科'
  const mode = discharge ? 'replay' : 'inpatient'
  const patientIdentity: Record<string, unknown> = {
    institute_id: opts.institute_id,
    patient_id: opts.patient_id,
    visit_id: opts.visit_id,
    name: opts.name,
    sex: opts.sex ?? '男',
    age: opts.age ?? '52岁',
    department,
    admission,
    discharge,
    stay_days: opts.stay_days !== undefined ? opts.stay_days : 5,
    mode,
    hospitalization_status: mode === 'replay' ? 'discharged' : 'inpatient',
    source: 'authorized_material',
  }
  if (opts.includeInpatNoKey !== false && 'inpat_no' in opts) {
    patientIdentity.inpat_no = opts.inpat_no
  }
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
    can_review: true,
    version: `ver-${opts.visit_id}`,
    warnings: [],
    blockers: [],
    patient_identity: patientIdentity,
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
        text: '社区获得性肺炎',
        locked: true,
        source: '诊断登记',
        evidence: [],
      },
      {
        key: 'discharge_dx',
        title: '出院诊断',
        text: '社区获得性肺炎',
        locked: true,
        source: '诊断登记',
        evidence: [],
      },
      {
        key: 'medication',
        title: '出院带药',
        text: '阿莫西林胶囊',
        locked: true,
        source: '有效处方',
        evidence: [],
      },
      {
        key: 'entry',
        title: '入院情况',
        text: `${opts.name}入院情况`,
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

function makeLoadResponse(draft: ReturnType<typeof makeAuthorizedDraft>, revision = 1) {
  return {
    data: {
      success: true,
      data: {
        exists: true,
        draft_revision: revision,
        material_version: draft.version,
        values: Object.fromEntries(draft.fields.map((f) => [f.key, f.text])),
        patient_identity: draft.patient_identity,
        prepared: draft,
      },
    },
  }
}

describe('MEDQC-AI-WORKSTATION-INPAT-NO-FIX-01 住院号显示一致性永久回归', () => {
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

  it('纯函数 resolveAdmissionIdentifierDisplay 覆盖真实住院号、同值、前导零、null/空串/空白/缺失与双空降级', () => {
    // 1. inpat_no != visit_id
    expect(
      resolveAdmissionIdentifierDisplay({ inpatNo: 'ZY20260001', visitId: 'VIS-2001' }),
    ).toEqual({
      kind: 'inpat_no',
      label: '住院号',
      value: 'ZY20260001',
      text: '住院号 ZY20260001',
    })
    // 2. inpat_no == visit_id
    expect(resolveAdmissionIdentifierDisplay({ inpatNo: 'VIS-2001', visitId: 'VIS-2001' })).toEqual(
      {
        kind: 'inpat_no',
        label: '住院号',
        value: 'VIS-2001',
        text: '住院号 VIS-2001',
      },
    )
    // 3. 前导零与超长住院号完整保留不截断
    expect(
      resolveAdmissionIdentifierDisplay({ inpatNo: '0002026008899001122', visitId: 'VIS-2003' }),
    ).toEqual({
      kind: 'inpat_no',
      label: '住院号',
      value: '0002026008899001122',
      text: '住院号 0002026008899001122',
    })
    // 4. null
    expect(resolveAdmissionIdentifierDisplay({ inpatNo: null, visitId: 'VIS-2001' })).toEqual({
      kind: 'visit_id',
      label: '就诊标识',
      value: 'VIS-2001',
      text: '就诊标识 VIS-2001',
    })
    // 5. 空串与纯空白
    expect(resolveAdmissionIdentifierDisplay({ inpatNo: '', visitId: 'VIS-2001' })?.text).toBe(
      '就诊标识 VIS-2001',
    )
    expect(
      resolveAdmissionIdentifierDisplay({ inpatNo: '   \t ', visitId: 'VIS-2001' })?.text,
    ).toBe('就诊标识 VIS-2001')
    // 6. 字段不存在
    expect(resolveAdmissionIdentifierDisplay({ visitId: 'VIS-2001' })?.text).toBe(
      '就诊标识 VIS-2001',
    )
    // 8. 两个字段均不可用
    expect(resolveAdmissionIdentifierDisplay({ inpatNo: null, visitId: '' })).toBeNull()
    expect(resolveAdmissionIdentifierDisplay({})).toBeNull()
  })

  it('场景 1/15：inpat_no 与 visit_id 不同时，顶部栏与 A4 病历纸均显示真实住院号 ZY20260001 且绝不出现「住院号 VIS-2001」', async () => {
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-1001', visit_id: 'VIS-2001' }
    const draft = makeAuthorizedDraft({
      institute_id: 'UNIT-A',
      patient_id: 'PAT-1001',
      visit_id: 'VIS-2001',
      name: '王权威',
      inpat_no: 'ZY20260001',
    })
    post.mockResolvedValueOnce(makeLoadResponse(draft))

    const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()

    const barSummary = wrapper.get('[data-testid="patient-bar-summary"]').text()
    const paperVisit = wrapper.get('[data-testid="paper-meta-visit"]')
    expect(barSummary).toContain('住院号 ZY20260001')
    expect(barSummary).not.toContain('VIS-2001')
    expect(paperVisit.text()).toBe('住院号 ZY20260001')
    expect(paperVisit.attributes('data-identifier-kind')).toBe('inpat_no')
    expect(wrapper.text()).not.toContain('住院号 VIS-2001')
    wrapper.unmount()
  })

  it('场景 2/3：inpat_no 与 visit_id 相同、以及含前导零超长住院号均语义准确且不截断', async () => {
    // 场景 2：同值
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-SAME', visit_id: 'VIS-2001' }
    post.mockResolvedValueOnce(
      makeLoadResponse(
        makeAuthorizedDraft({
          institute_id: 'UNIT-A',
          patient_id: 'PAT-SAME',
          visit_id: 'VIS-2001',
          name: '同值患者',
          inpat_no: 'VIS-2001',
        }),
      ),
    )
    const wSame = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()
    expect(wSame.get('[data-testid="patient-bar-summary"]').text()).toContain('住院号 VIS-2001')
    expect(wSame.get('[data-testid="paper-meta-visit"]').text()).toBe('住院号 VIS-2001')
    expect(wSame.get('[data-testid="paper-meta-visit"]').attributes('data-identifier-kind')).toBe(
      'inpat_no',
    )
    wSame.unmount()

    // 场景 3：前导零 + 超长字符串（>16 位），必须完整保留不截断
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-ZERO', visit_id: 'VIS-2003' }
    post.mockResolvedValueOnce(
      makeLoadResponse(
        makeAuthorizedDraft({
          institute_id: 'UNIT-A',
          patient_id: 'PAT-ZERO',
          visit_id: 'VIS-2003',
          name: '前导零患者',
          inpat_no: '0002026008899001122',
        }),
      ),
    )
    const wZero = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()
    expect(wZero.get('[data-testid="patient-bar-summary"]').text()).toContain(
      '住院号 0002026008899001122',
    )
    expect(wZero.get('[data-testid="paper-meta-visit"]').text()).toBe('住院号 0002026008899001122')
    expect(wZero.get('[data-testid="paper-meta-visit"]').text()).not.toContain('…')
    wZero.unmount()
  })

  it.each([
    { label: 'null', inpat_no: null, includeInpatNoKey: true },
    { label: '空字符串', inpat_no: '', includeInpatNoKey: true },
    { label: '纯空白', inpat_no: '   \t ', includeInpatNoKey: true },
    { label: '字段不存在', inpat_no: undefined, includeInpatNoKey: false },
  ])(
    '场景 4/5/6/7：inpat_no 为 $label 时，顶部栏与 A4 病历纸均明确标注「就诊标识」且不冒充住院号',
    async (tc) => {
      reactiveRoute.query = {
        institute_id: 'UNIT-A',
        patient_id: 'PAT-MISS',
        visit_id: 'VIS-NO-INPAT',
      }
      post.mockResolvedValueOnce(
        makeLoadResponse(
          makeAuthorizedDraft({
            institute_id: 'UNIT-A',
            patient_id: 'PAT-MISS',
            visit_id: 'VIS-NO-INPAT',
            name: '无住院号患者',
            inpat_no: tc.inpat_no,
            includeInpatNoKey: tc.includeInpatNoKey,
          }),
        ),
      )
      const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
      await flushPromises()

      expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain(
        '就诊标识 VIS-NO-INPAT',
      )
      expect(wrapper.get('[data-testid="paper-meta-visit"]').text()).toBe('就诊标识 VIS-NO-INPAT')
      expect(
        wrapper.get('[data-testid="paper-meta-visit"]').attributes('data-identifier-kind'),
      ).toBe('visit_id')
      expect(wrapper.text()).not.toContain('住院号 VIS-NO-INPAT')
      wrapper.unmount()
    },
  )

  it('场景 8：inpat_no 与 visit_id 均不可用时 A4 病历纸安全隐藏标识项', () => {
    const draft = makeAuthorizedDraft({
      institute_id: 'UNIT-A',
      patient_id: 'PAT-EMPTY',
      visit_id: '',
      name: '双空患者',
      inpat_no: '',
    })
    const wrapper = mount(DischargePaper, {
      props: {
        draft: draft as never,
        proseFields: draft.fields.filter((f) => !f.locked) as never,
        values: Object.fromEntries(draft.fields.map((f) => [f.key, f.text])),
        patientMeta: { name: '双空患者', inpatNo: '', visitId: '' },
        medicationLabel: '有效处方',
        decision: 'pending',
        diffNotes: {},
        canUndoField: () => false,
      },
    })
    expect(wrapper.find('[data-testid="paper-meta-visit"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('场景 9：URL 携带伪造 inpat_no 及患者信息时被清理并完全忽略，只显示服务端授权住院号', async () => {
    reactiveRoute.query = {
      institute_id: 'UNIT-A',
      patient_id: 'PAT-1001',
      visit_id: 'VIS-2001',
      inpat_no: 'FAKE999999',
      name: 'SPOOFED_NAME',
      department: 'FAKE_DEPT',
    }
    post.mockResolvedValueOnce(
      makeLoadResponse(
        makeAuthorizedDraft({
          institute_id: 'UNIT-A',
          patient_id: 'PAT-1001',
          visit_id: 'VIS-2001',
          name: '王权威',
          inpat_no: 'ZY20260001',
        }),
      ),
    )

    const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()

    expect(mockRouter.replace).toHaveBeenCalledWith({
      name: 'WorkstationV5PatientWorkstation',
      query: { institute_id: 'UNIT-A', patient_id: 'PAT-1001', visit_id: 'VIS-2001' },
    })
    expect(wrapper.text()).not.toContain('FAKE999999')
    expect(wrapper.text()).not.toContain('SPOOFED_NAME')
    expect(wrapper.text()).not.toContain('FAKE_DEPT')
    expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain('住院号 ZY20260001')
    expect(wrapper.get('[data-testid="paper-meta-visit"]').text()).toBe('住院号 ZY20260001')
    wrapper.unmount()
  })

  it('场景 10/11：切换不同患者及同一患者不同住院次数时，住院号立即切换且无旧值残留', async () => {
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-MULTI', visit_id: 'VIS-M1' }
    post.mockResolvedValueOnce(
      makeLoadResponse(
        makeAuthorizedDraft({
          institute_id: 'UNIT-A',
          patient_id: 'PAT-MULTI',
          visit_id: 'VIS-M1',
          name: '周复诊',
          inpat_no: 'ZY20261001',
          department: '呼吸内科',
        }),
      ),
    )
    const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()
    expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain('住院号 ZY20261001')
    expect(wrapper.get('[data-testid="paper-meta-visit"]').text()).toBe('住院号 ZY20261001')

    // 同一患者第二次住院
    post.mockResolvedValueOnce(
      makeLoadResponse(
        makeAuthorizedDraft({
          institute_id: 'UNIT-A',
          patient_id: 'PAT-MULTI',
          visit_id: 'VIS-M2',
          name: '周复诊',
          inpat_no: 'ZY20262002',
          department: '心血管内科',
        }),
      ),
    )
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-MULTI', visit_id: 'VIS-M2' }
    await flushPromises()
    expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain('住院号 ZY20262002')
    expect(wrapper.get('[data-testid="paper-meta-visit"]').text()).toBe('住院号 ZY20262002')
    expect(wrapper.text()).not.toContain('ZY20261001')

    // 切换到另一位缺失住院号的患者
    post.mockResolvedValueOnce(
      makeLoadResponse(
        makeAuthorizedDraft({
          institute_id: 'UNIT-A',
          patient_id: 'PAT-B',
          visit_id: 'VIS-B2',
          name: '患者乙',
          inpat_no: '',
          department: '神经内科',
        }),
      ),
    )
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-B', visit_id: 'VIS-B2' }
    await flushPromises()
    expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain('就诊标识 VIS-B2')
    expect(wrapper.get('[data-testid="paper-meta-visit"]').text()).toBe('就诊标识 VIS-B2')
    expect(wrapper.text()).not.toContain('ZY20262002')
    wrapper.unmount()
  })

  it('场景 12：患者 A 请求迟到返回时不得覆盖患者 B 的住院号与身份信息', async () => {
    let resolveA!: (v: unknown) => void
    post.mockImplementationOnce(
      () =>
        new Promise((r) => {
          resolveA = r
        }),
    )

    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-A', visit_id: 'VIS-A1' }
    const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()

    post.mockResolvedValueOnce(
      makeLoadResponse(
        makeAuthorizedDraft({
          institute_id: 'UNIT-A',
          patient_id: 'PAT-B',
          visit_id: 'VIS-B1',
          name: '患者乙',
          inpat_no: 'ZY20260002',
        }),
      ),
    )
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-B', visit_id: 'VIS-B1' }
    await flushPromises()
    expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain('住院号 ZY20260002')
    expect(wrapper.get('[data-testid="paper-meta-visit"]').text()).toBe('住院号 ZY20260002')

    // 患者 A 迟到返回
    resolveA(
      makeLoadResponse(
        makeAuthorizedDraft({
          institute_id: 'UNIT-A',
          patient_id: 'PAT-A',
          visit_id: 'VIS-A1',
          name: '迟到患者甲',
          inpat_no: 'ZY20260001',
        }),
      ),
    )
    await flushPromises()
    expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain('住院号 ZY20260002')
    expect(wrapper.get('[data-testid="paper-meta-visit"]').text()).toBe('住院号 ZY20260002')
    expect(wrapper.text()).not.toContain('ZY20260001')
    wrapper.unmount()
  })

  it('场景 13：从正常病例切换到 403 / 加载失败 / 三键不匹配时，绝不残留旧患者住院号且不误标住院号', async () => {
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-1001', visit_id: 'VIS-2001' }
    post.mockResolvedValueOnce(
      makeLoadResponse(
        makeAuthorizedDraft({
          institute_id: 'UNIT-A',
          patient_id: 'PAT-1001',
          visit_id: 'VIS-2001',
          name: '王权威',
          inpat_no: 'ZY20260001',
        }),
      ),
    )
    const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()
    expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain('住院号 ZY20260001')

    // 切换到 403 无权病例
    post.mockRejectedValueOnce({ response: { status: 403, data: { detail: '无权访问该病例' } } })
    post.mockRejectedValueOnce({ response: { status: 403, data: { detail: '无权访问该病例' } } })
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-403', visit_id: 'VIS-403' }
    await flushPromises()
    expect(wrapper.find('[data-testid="workstation-identity-blocked"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('ZY20260001')
    expect(wrapper.text()).not.toContain('住院号 VIS-403')

    // 切换到服务端三键不匹配病例
    const mismatchDraft = makeAuthorizedDraft({
      institute_id: 'UNIT-A',
      patient_id: 'PAT-OTHER',
      visit_id: 'VIS-OTHER',
      name: '串病例',
      inpat_no: 'ZY99999999',
    })
    post.mockResolvedValueOnce(makeLoadResponse(mismatchDraft))
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-MIS', visit_id: 'VIS-MIS' }
    await flushPromises()
    expect(wrapper.find('[data-testid="workstation-identity-blocked"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('ZY20260001')
    expect(wrapper.text()).not.toContain('ZY99999999')
    expect(wrapper.text()).not.toContain('住院号 VIS-MIS')

    // 切换到 503 加载失败病例
    post.mockRejectedValueOnce({ response: { status: 503, data: { detail: '病历读取失败' } } })
    post.mockRejectedValueOnce({ response: { status: 503, data: { detail: '病历读取失败' } } })
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-ERR', visit_id: 'VIS-ERR' }
    await flushPromises()
    expect(wrapper.text()).not.toContain('ZY20260001')
    expect(wrapper.text()).not.toContain('住院号 VIS-ERR')
    wrapper.unmount()
  })

  it('场景 14：草稿恢复、重新生成与审核后，顶部栏与 A4 病历纸住院号始终保持一致', async () => {
    reactiveRoute.query = { institute_id: 'UNIT-A', patient_id: 'PAT-1001', visit_id: 'VIS-2001' }
    const draft = makeAuthorizedDraft({
      institute_id: 'UNIT-A',
      patient_id: 'PAT-1001',
      visit_id: 'VIS-2001',
      name: '王权威',
      inpat_no: 'ZY20260001',
    })
    // 1. 恢复草稿
    post.mockResolvedValueOnce(makeLoadResponse(draft, 2))
    const wrapper = mount(PatientDoctorWorkstationView, { global: { stubs } })
    await flushPromises()
    expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain('住院号 ZY20260001')
    expect(wrapper.get('[data-testid="paper-meta-visit"]').text()).toBe('住院号 ZY20260001')

    // 2. 自检 + 审核通过
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          check_id: 'chk-1',
          can_approve: true,
          problems: [],
          tasks: {},
          must_fix: [],
          targeted_checks: [],
          notices: [],
          passed_rules: [],
          stats: { must_fix: 0, targeted: 0, notice: 0, passed: 5 },
          medication_status: 'available',
          issues: [],
        },
      },
    })
    post.mockResolvedValueOnce({
      data: {
        success: true,
        data: {
          text: '出院记录正文',
          docx: btoa('fake-docx'),
          pdf: btoa('fake-pdf'),
          sections: Object.fromEntries(draft.fields.map((f) => [f.key, f.text])),
          completed_at: '2026-03-06 11:30',
        },
      },
    })

    const checkBtn = wrapper.findAll('button').find((b) => b.text().includes('自检'))
    expect(checkBtn).toBeTruthy()
    await checkBtn!.trigger('click')
    await flushPromises()

    const reviewBtn = wrapper.findAll('button').find((b) => b.text().includes('审核'))
    expect(reviewBtn).toBeTruthy()
    await reviewBtn!.trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="patient-bar-summary"]').text()).toContain('住院号 ZY20260001')
    expect(wrapper.get('[data-testid="paper-meta-visit"]').text()).toBe('住院号 ZY20260001')
    expect(wrapper.text()).not.toContain('住院号 VIS-2001')
    wrapper.unmount()
  })
})
