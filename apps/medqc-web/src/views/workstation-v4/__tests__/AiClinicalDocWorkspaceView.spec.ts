import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { reactive } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ensureClinicalSourceModeInitialized } from '@/api/clinicalSources'
import { ApiService } from '@/services/apiService'
import { loadCurrentMedicalRecord } from '@/services/current-medical-record'
import { listMdtVersions, MdtPrepareError } from '@/services/mdt-material-service'
import { isClinicalSourceModeInitialized } from '@/utils/clinical-source'
import AiClinicalDocWorkspaceView from '../AiClinicalDocWorkspaceView.vue'
import AiClinicalDocIcon from '../components/ai-clinical-doc/AiClinicalDocIcon.vue'
import AiClinicalDocPatientPicker from '../components/ai-clinical-doc/AiClinicalDocPatientPicker.vue'

const currentDir = dirname(fileURLToPath(import.meta.url))

const routeState = reactive<{
  path: string
  query: Record<string, string | undefined>
}>({
  path: '/workstation-v5/ai-clinical-doc',
  query: {},
})

const routerPushMock = vi.fn(async (target: { path?: string; query?: Record<string, string> }) => {
  routeState.path = target.path || '/workstation-v5/ai-clinical-doc'
  routeState.query = { ...(target.query || {}) }
})

vi.mock('vue-router', () => ({
  useRoute: () => routeState,
  useRouter: () => ({
    push: routerPushMock,
    replace: vi.fn(),
  }),
}))

vi.mock('@/api/clinicalSources', () => ({
  ensureClinicalSourceModeInitialized: vi.fn().mockResolvedValue(undefined),
}))

vi.mock('@/services/clinical-demo-ward-service', () => ({
  CLINICAL_DEMO_WARD_API_BASE: '/api/v1/clinical-demo-ward',
  fetchClinicalDemoWardStatus: vi.fn().mockResolvedValue({
    allowed: false,
    banner_text: '演示数据·仅供体验',
    active_session: {
      demo_mode: 'official',
      source_id: null,
      state_source_id: null,
      ward_id: '',
      demo_clock: '',
      active_milestone: null,
    },
    standard_wards: [],
    historical_source: { available: false, reason_code: 'permission_denied', message: '', wards: [] },
  }),
  updateClinicalDemoWardSession: vi.fn(),
  advanceClinicalDemoWardDay: vi.fn(),
  resetClinicalDemoWard: vi.fn(),
  extractDemoWardErrorMessage: (_err: unknown, fallback: string) => fallback,
}))

vi.mock('@/utils/clinical-source', () => ({
  clinicalSourceForRequest: vi.fn(() => 'independent_cdm'),
  isClinicalSourceModeInitialized: vi.fn(() => true),
  onClinicalSourceChange: vi.fn(() => () => {}),
  syncPageClinicalSourceFromUrl: vi.fn(() => false),
}))

vi.mock('@/services/apiService', () => ({
  ApiService: {
    getRaw: vi.fn(),
  },
}))

vi.mock('@/services/current-medical-record', () => ({
  loadCurrentMedicalRecord: vi.fn(),
}))

vi.mock('@/services/mdt-material-service', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/mdt-material-service')>()
  return {
    ...actual,
    listMdtVersions: vi.fn(),
  }
})

vi.mock('../components/DischargeRecordPanel.vue', () => ({
  __esModule: true,
  default: {
    name: 'DischargeRecordPanel',
    props: {
      identity: { type: Object, default: null },
      documents: { type: Array, default: () => [] },
      patientMeta: { type: Object, default: null },
      autoBootstrap: { type: Boolean, default: false },
      strictAuthoritativeIdentity: { type: Boolean, default: false },
    },
    emits: ['open-document', 'identity-state'],
    template: `
      <div
        data-testid="stub-discharge-panel"
        :data-visit-id="identity?.visit_id"
        :data-patient-id="identity?.patient_id"
        :data-institute-id="identity?.institute_id"
        :data-doc-count="documents?.length ?? 0"
      />
    `,
  },
}))

vi.mock('../components/WardRoundPanel.vue', () => ({
  __esModule: true,
  default: {
    name: 'WardRoundPanel',
    props: {
      visitId: { type: String, default: '' },
      instituteId: { type: String, default: '' },
      patientId: { type: String, default: '' },
    },
    emits: ['open-document'],
    template: `
      <div
        data-testid="stub-ward-round-panel"
        :data-visit-id="visitId"
        :data-patient-id="patientId"
        :data-institute-id="instituteId"
      />
    `,
  },
}))

vi.mock('../components/MdtSetupModal.vue', () => ({
  __esModule: true,
  default: {
    name: 'MdtSetupModal',
    props: {
      open: { type: Boolean, default: false },
      caseRef: { type: Object, default: null },
      regeneration: { type: Object, default: null },
    },
    emits: ['update:open', 'review'],
    template: `
      <div
        v-if="open"
        data-testid="stub-mdt-setup-modal"
        :data-visit-id="caseRef?.visit_id"
        :data-regen-material="regeneration?.materialId || ''"
      >
        <button type="button" data-testid="stub-mdt-enter-review" @click="$emit('review', 'mdt-mat-01')">
          进入审核
        </button>
        <button type="button" data-testid="stub-mdt-close-modal" @click="$emit('update:open', false)">
          关闭弹窗
        </button>
      </div>
    `,
  },
}))

vi.mock('../MdtMaterialView.vue', () => ({
  __esModule: true,
  default: {
    name: 'MdtMaterialView',
    props: {
      caseRef: { type: Object, default: null },
      materialId: { type: String, default: '' },
    },
    emits: ['back', 'regenerate'],
    template: `
      <div
        data-testid="stub-mdt-material-view"
        :data-visit-id="caseRef?.visit_id"
        :data-material-id="materialId"
      >
        <button type="button" data-testid="stub-mdt-review-back" @click="$emit('back')">返回</button>
        <button
          type="button"
          data-testid="stub-mdt-review-regen"
          @click="$emit('regenerate', { material_id: materialId, revision: 2 }, 'hint-1')"
        >重新生成</button>
      </div>
    `,
  },
}))

vi.mock('../semantic-rules/components/QCRecordCompareWorkbench.vue', () => ({
  __esModule: true,
  default: {
    name: 'QCRecordCompareWorkbench',
    props: {
      providedDocuments: { type: Array, default: () => [] },
      visitId: { type: String, default: '' },
    },
    template: '<div data-testid="stub-doc-workbench" :data-visit-id="visitId" />',
  },
}))

const SAMPLE_RECORDS = [
  {
    id: 'V-A1',
    visit_id: 'V-A1',
    patient_id: 'P-A',
    institute_id: 'INST-1',
    name: '合成患者甲',
    sex: '男',
    age: 62,
    department: '肿瘤内科',
    admission_date: '2026-11-01',
    discharge_date: '2026-11-12',
    hospitalization_status: 'discharged',
    diagnosis: '肺恶性肿瘤',
  },
  {
    id: 'V-A2',
    visit_id: 'V-A2',
    patient_id: 'P-A',
    institute_id: 'INST-1',
    name: '合成患者甲',
    sex: '男',
    age: 62,
    department: '肿瘤内科',
    admission_date: '2026-12-01',
    discharge_date: '',
    hospitalization_status: 'inpatient',
    diagnosis: '肺恶性肿瘤复查',
  },
  {
    id: 'V-B1',
    visit_id: 'V-B1',
    patient_id: 'P-B',
    institute_id: 'INST-1',
    name: '合成患者乙',
    sex: '女',
    age: 54,
    department: '呼吸内科',
    admission_date: '2026-12-05',
    discharge_date: '',
    hospitalization_status: 'inpatient',
    diagnosis: '社区获得性肺炎',
  },
]

const sharedStubs = {
  AModal: {
    props: { open: { type: Boolean, default: false } },
    emits: ['cancel'],
    template: '<div v-if="open" data-testid="modal-stub"><slot name="title" /><slot /></div>',
  },
  'a-modal': {
    props: { open: { type: Boolean, default: false } },
    emits: ['cancel'],
    template: '<div v-if="open" data-testid="modal-stub"><slot name="title" /><slot /></div>',
  },
  ADrawer: {
    props: { open: { type: Boolean, default: false }, title: { type: String, default: '' } },
    emits: ['close'],
    template: '<div v-if="open" data-testid="drawer-stub"><slot /></div>',
  },
  'a-drawer': {
    props: { open: { type: Boolean, default: false }, title: { type: String, default: '' } },
    emits: ['close'],
    template: '<div v-if="open" data-testid="drawer-stub"><slot /></div>',
  },
  ASpin: { template: '<span data-testid="spin-stub" />' },
  'a-spin': { template: '<span data-testid="spin-stub" />' },
  HospitalLoading: { template: '<div data-testid="loading-stub" />' },
}

const mountedWrappers: VueWrapper[] = []

function mountWorkspace() {
  const wrapper = mount(AiClinicalDocWorkspaceView, {
    global: {
      stubs: sharedStubs,
    },
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

describe('AI临床文书独立工作台（AiClinicalDocWorkspaceView）', () => {
  beforeEach(() => {
    routeState.path = '/workstation-v5/ai-clinical-doc'
    routeState.query = {}
    routerPushMock.mockClear()
    vi.mocked(isClinicalSourceModeInitialized).mockReturnValue(true)
    vi.mocked(ensureClinicalSourceModeInitialized).mockResolvedValue(undefined)
    vi.mocked(ApiService.getRaw).mockResolvedValue({
      data: {
        records: SAMPLE_RECORDS,
        total: SAMPLE_RECORDS.length,
        page: 1,
      },
    } as never)
    vi.mocked(loadCurrentMedicalRecord).mockResolvedValue({
      success: true,
      data: {
        visit_id: 'V-A2',
        patient_id: 'P-A',
        institute_id: 'INST-1',
        documents: [{ key: 'doc-1', document_id: 'doc-1', title: '入院记录', content: '合成正文' }],
      },
    } as never)
    vi.mocked(listMdtVersions).mockResolvedValue({
      materials: [],
      review_enabled: true,
    })
  })

  afterEach(() => {
    while (mountedWrappers.length) {
      mountedWrappers.pop()?.unmount()
    }
    vi.clearAllMocks()
  })

  it('首屏渲染标题、副标题、三大核心入口卡片及诚实合规说明条，不渲染虚假统计或伪造历史列表', () => {
    const wrapper = mountWorkspace()
    expect(wrapper.find('h1.mq-page-title').text()).toBe('AI临床文书')
    expect(wrapper.text()).toContain('基于患者病历，智能生成临床文书草稿。')
    expect(wrapper.find('[data-testid="ai-doc-card-mdt"]').text()).toContain('MDT要点')
    expect(wrapper.find('[data-testid="ai-doc-start-mdt"]').text()).toContain('生成MDT要点')
    expect(wrapper.find('[data-testid="ai-doc-card-ward-round"]').text()).toContain('查房要点')
    expect(wrapper.find('[data-testid="ai-doc-start-ward-round"]').text()).toContain('生成查房要点')
    expect(wrapper.find('[data-testid="ai-doc-card-discharge"]').text()).toContain('出院记录')
    expect(wrapper.find('[data-testid="ai-doc-start-discharge"]').text()).toContain('生成出院记录')

    const compliance = wrapper.get('[data-testid="ai-doc-compliance-bar"]').text()
    expect(compliance).toContain('患者住院三键隔离')
    expect(compliance).toContain('不自动写入正式病历')

    // 确认 3 枚医疗 SVG 图标正常渲染（非 Emoji）
    const icons = wrapper.findAllComponents(AiClinicalDocIcon)
    expect(icons.length).toBeGreaterThanOrEqual(3)
    for (const icon of icons) {
      expect(icon.find('svg').exists()).toBe(true)
    }
  })

  it('点击文书入口打开患者选择器，清晰标识同一患者多次住院并准确绑定三键进入出院记录生成', async () => {
    const wrapper = mountWorkspace()
    await flushPromises()

    await wrapper.get('[data-testid="ai-doc-start-discharge"]').trigger('click')
    await flushPromises()

    expect(ApiService.getRaw).toHaveBeenCalledWith(
      '/api/medical-records/workstation',
      expect.objectContaining({
        page: 1,
        qc_summary_mode: 'deferred',
        source_id: 'independent_cdm',
      }),
      expect.objectContaining({ skipErrorToast: true }),
    )

    // 同一患者（P-A）有两次住院记录 V-A1 和 V-A2，均应标出多次住院徽标
    const multiBadges = wrapper.findAll('[data-testid="ai-doc-picker-multi-visit-badge"]')
    expect(multiBadges).toHaveLength(2)
    expect(multiBadges[0].text()).toContain('多次住院')

    // 确认按钮在未选中时禁用
    expect(wrapper.get('[data-testid="ai-doc-picker-confirm-btn"]').attributes('disabled')).toBeDefined()

    // 明确选定第二次住院 V-A2
    await wrapper.get('[data-testid="ai-doc-picker-row-V-A2"]').trigger('click')
    await wrapper.get('[data-testid="ai-doc-picker-confirm-btn"]').trigger('click')
    await flushPromises()

    expect(routerPushMock).toHaveBeenCalledWith({
      path: '/workstation-v5/ai-clinical-doc',
      query: {
        tool: 'discharge',
        institute_id: 'INST-1',
        patient_id: 'P-A',
        visit_id: 'V-A2',
      },
    })

    const dischargePanel = wrapper.get('[data-testid="stub-discharge-panel"]')
    expect(dischargePanel.attributes('data-institute-id')).toBe('INST-1')
    expect(dischargePanel.attributes('data-patient-id')).toBe('P-A')
    expect(dischargePanel.attributes('data-visit-id')).toBe('V-A2')
    expect(dischargePanel.attributes('data-doc-count')).toBe('1')
    expect(wrapper.get('[data-testid="ai-doc-patient-name"]').text()).toBe('合成患者甲')
    expect(wrapper.get('[data-testid="ai-doc-review-notice"]').text()).toContain(
      'AI 生成内容须由医生审阅确认，不自动写入正式病历',
    )
  })

  it('跨患者切换时彻底清空旧患者文书与状态，丢弃旧患者迟到响应，避免任何串用', async () => {
    let resolvePatientADocs: ((value: unknown) => void) | undefined
    vi.mocked(loadCurrentMedicalRecord)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolvePatientADocs = resolve
          }) as never,
      )
      .mockResolvedValueOnce({
        success: true,
        data: {
          visit_id: 'V-B1',
          patient_id: 'P-B',
          institute_id: 'INST-1',
          documents: [
            { key: 'doc-b1', document_id: 'doc-b1', title: '乙患者病程', content: '乙正文' },
            { key: 'doc-b2', document_id: 'doc-b2', title: '乙患者检验', content: '乙检验' },
          ],
        },
      } as never)

    routeState.query = {
      tool: 'discharge',
      institute_id: 'INST-1',
      patient_id: 'P-A',
      visit_id: 'V-A1',
    }
    const wrapper = mountWorkspace()
    await flushPromises()
    expect(wrapper.get('[data-testid="stub-discharge-panel"]').attributes('data-visit-id')).toBe(
      'V-A1',
    )

    // 点击「重新选择患者」切换至患者乙 V-B1
    await wrapper.get('[data-testid="ai-doc-reselect-patient"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="ai-doc-picker-row-V-B1"]').trigger('click')
    await wrapper.get('[data-testid="ai-doc-picker-confirm-btn"]').trigger('click')
    await flushPromises()

    // 此时患者甲的迟到文书请求才返回，必须被丢弃，不能覆写患者乙的 2 份文书
    resolvePatientADocs?.({
      success: true,
      data: {
        visit_id: 'V-A1',
        patient_id: 'P-A',
        institute_id: 'INST-1',
        documents: [{ key: 'doc-a-late', document_id: 'doc-a-late', title: '甲迟到文书' }],
      },
    })
    await flushPromises()

    const panel = wrapper.get('[data-testid="stub-discharge-panel"]')
    expect(panel.attributes('data-patient-id')).toBe('P-B')
    expect(panel.attributes('data-visit-id')).toBe('V-B1')
    expect(panel.attributes('data-doc-count')).toBe('2')
    expect(wrapper.get('[data-testid="ai-doc-patient-name"]').text()).toBe('合成患者乙')
  })

  it('支持直接通过 URL 进入查房要点并刷新恢复，且可返回工作台清空患者上下文', async () => {
    routeState.query = {
      tool: 'ward-round',
      institute_id: 'INST-1',
      patient_id: 'P-B',
      visit_id: 'V-B1',
    }
    const wrapper = mountWorkspace()
    await flushPromises()

    const wardPanel = wrapper.get('[data-testid="stub-ward-round-panel"]')
    expect(wardPanel.attributes('data-institute-id')).toBe('INST-1')
    expect(wardPanel.attributes('data-patient-id')).toBe('P-B')
    expect(wardPanel.attributes('data-visit-id')).toBe('V-B1')
    expect(wrapper.get('[data-testid="ai-doc-patient-name"]').text()).toBe('合成患者乙')

    await wrapper.get('[data-testid="ai-doc-back-hub"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="ai-doc-card-grid"]').exists()).toBe(true)
  })

  it('F5 刷新或深链接进入时先等待临床数据源初始化完成，再挂载生成面板与请求病历文书（防 409 竞态）', async () => {
    let resolveInit: (() => void) | undefined
    vi.mocked(isClinicalSourceModeInitialized).mockReturnValue(false)
    vi.mocked(ensureClinicalSourceModeInitialized).mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolveInit = resolve
        }),
    )

    routeState.query = {
      tool: 'discharge',
      institute_id: 'INST-1',
      patient_id: 'P-A',
      visit_id: 'V-A2',
    }
    const wrapper = mountWorkspace()
    await flushPromises()

    // 初始化完成前不挂载 DischargeRecordPanel，也不提前发起 loadCurrentMedicalRecord
    expect(wrapper.find('[data-testid="ai-doc-source-loading"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="stub-discharge-panel"]').exists()).toBe(false)
    expect(loadCurrentMedicalRecord).not.toHaveBeenCalled()

    // 初始化完成后自动挂载并加载病历文书
    resolveInit?.()
    await flushPromises()

    expect(wrapper.find('[data-testid="ai-doc-source-loading"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="stub-discharge-panel"]').attributes('data-visit-id')).toBe(
      'V-A2',
    )
    expect(loadCurrentMedicalRecord).toHaveBeenCalledTimes(1)
  })

  it('MDT 端到端衔接 MdtSetupModal、真实版本列表与内嵌 MdtMaterialView，并妥善处理 403 权限提示与切患者清理', async () => {
    vi.mocked(listMdtVersions).mockResolvedValueOnce({
      materials: [
        {
          job_id: 'job-1',
          material_id: 'mdt-mat-01',
          version: 1,
          status: 'draft',
          review_enabled: true,
          cutoff_time: '2026-12-08T10:00:00+08:00',
          mode: 'live',
          created_at: '2026-12-08T10:05:00+08:00',
        },
      ],
      review_enabled: true,
    })

    routeState.query = {
      tool: 'mdt',
      institute_id: 'INST-1',
      patient_id: 'P-A',
      visit_id: 'V-A2',
    }
    const wrapper = mountWorkspace()
    await flushPromises()

    // 进入 MDT 自动打开准备弹窗，同时工作区壳层保留版本列表
    expect(wrapper.find('[data-testid="stub-mdt-setup-modal"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="ai-doc-mdt-version-mdt-mat-01"]').exists()).toBe(true)

    // 从准备弹窗进入审核 -> 切换为内嵌 MdtMaterialView
    await wrapper.get('[data-testid="stub-mdt-enter-review"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="stub-mdt-setup-modal"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="stub-mdt-material-view"]').attributes('data-material-id')).toBe(
      'mdt-mat-01',
    )

    // 审核页触发重新生成 -> 回到 MdtSetupModal 并携带 regeneration
    await wrapper.get('[data-testid="stub-mdt-review-regen"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="stub-mdt-setup-modal"]').attributes('data-regen-material')).toBe(
      'mdt-mat-01',
    )

    // 切换至无 MDT 权限的病例（403）-> 清理旧版列表并展示友好错误提示
    vi.mocked(listMdtVersions).mockRejectedValue(new MdtPrepareError('无权访问此材料。', 403))
    routeState.query = {
      tool: 'mdt',
      institute_id: 'INST-1',
      patient_id: 'P-B',
      visit_id: 'V-B1',
    }
    await flushPromises()

    await wrapper.get('[data-testid="stub-mdt-close-modal"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="ai-doc-mdt-version-mdt-mat-01"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="ai-doc-mdt-versions-error"]').text()).toContain('无权访问此材料')
  })

  it('患者选择器具备加载态、空态、错误重试与防重复提交能力', async () => {
    let resolveFirst: ((value: unknown) => void) | undefined
    vi.mocked(ApiService.getRaw)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirst = resolve
          }) as never,
      )
      .mockRejectedValueOnce(new Error('网络暂时不可用'))
      .mockResolvedValueOnce({ data: { records: [], total: 0, page: 1 } } as never)

    const picker = mount(AiClinicalDocPatientPicker, {
      props: {
        open: true,
        targetToolLabel: 'MDT要点',
        targetToolIcon: 'mdt',
      },
      global: {
        stubs: sharedStubs,
      },
    })
    mountedWrappers.push(picker)
    await flushPromises()

    // 加载态下检索按钮禁用，防重复点击
    expect(picker.find('[data-testid="ai-doc-picker-loading"]').exists()).toBe(true)
    expect(picker.get('[data-testid="ai-doc-picker-search-btn"]').attributes('disabled')).toBeDefined()
    expect(ApiService.getRaw).toHaveBeenCalledTimes(1)

    resolveFirst?.({ data: { records: SAMPLE_RECORDS, total: 3, page: 1 } })
    await flushPromises()

    // 触发失败的检索 -> 错误态与重试
    await picker.get('[data-testid="ai-doc-picker-search-input"]').setValue('不存在患者')
    await picker.get('[data-testid="ai-doc-picker-search-btn"]').trigger('submit')
    await flushPromises()
    expect(picker.get('[data-testid="ai-doc-picker-error"]').text()).toContain('读取患者列表失败')

    // 点击重试 -> 空态
    await picker.get('[data-testid="ai-doc-picker-retry-btn"]').trigger('click')
    await flushPromises()
    expect(picker.get('[data-testid="ai-doc-picker-empty"]').text()).toContain('未找到符合条件的患者住院记录')
  })

  it('新建 AI 临床文书模块严禁引用或发起任何 AI 业务助手请求，且病历池原三入口保持完好', () => {
    const newFiles = [
      resolve(currentDir, '../AiClinicalDocWorkspaceView.vue'),
      resolve(currentDir, '../components/ai-clinical-doc/AiClinicalDocPatientPicker.vue'),
      resolve(currentDir, '../components/ai-clinical-doc/AiClinicalDocIcon.vue'),
      resolve(currentDir, '../styles/ai-clinical-doc.css'),
    ]
    for (const filePath of newFiles) {
      const content = readFileSync(filePath, 'utf8')
      expect(content).not.toMatch(/businessAgent|qc-agent\/business|BusinessAgent/i)
    }

    // 核验新样式文件无硬编码 hex 色值与旧 --workstation-* 变量
    const cssSource = readFileSync(resolve(currentDir, '../styles/ai-clinical-doc.css'), 'utf8')
    expect(cssSource).not.toMatch(/#[0-9a-fA-F]{3,8}\b/)
    expect(cssSource).not.toContain('--workstation-')

    // 核验病历池抽屉与 AI 速读原有三入口保留
    const drawerSource = readFileSync(
      resolve(currentDir, '../components/CurrentMedicalRecordDrawer.vue'),
      'utf8',
    )
    expect(drawerSource).toContain('drawer-tab-discharge')
    expect(drawerSource).toContain('drawer-tab-ward-round')
    expect(drawerSource).toContain('drawer-tab-panorama')

    const panoramaSource = readFileSync(
      resolve(currentDir, '../components/PatientPanoramaPanel.vue'),
      'utf8',
    )
    expect(panoramaSource).toContain('MdtSetupModal')
  })
})
