import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { reactive } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ensureClinicalSourceModeInitialized } from '@/api/clinicalSources'
import { loadCurrentMedicalRecord } from '@/services/current-medical-record'
import { clinicalSourceForRequest } from '@/utils/clinical-source'
import {
  createWardTodos,
  deleteWardTodo,
  fetchMorningWorklist,
  fetchSbarWorklist,
  fetchTomorrowWorklist,
  fetchWardCaseDynamics,
  fetchWardRoster,
  fetchWardTodos,
  generateWardDailyNote,
  markWardViewed,
  patchWardTodo,
  prepareWardDailyNote,
  rewriteWardDailyNote,
  saveWardDailyNoteDraft,
  updateWardHandoverOrder,
  updateWardPatientState,
  WardAssistantApiError,
  type WardDailyNoteDraft,
  type WardRosterPatient,
  type WardRosterResponse,
  type WardTodoListResponse,
} from '@/services/ward-assistant-service'
import { createPinia, setActivePinia } from 'pinia'
import { useAuthStore } from '@/stores/auth'
import { ApiService } from '@/services/apiService'
import AiClinicalDocWorkspaceView from '../AiClinicalDocWorkspaceView.vue'
import WardAssistantPatientWorkspace from '../components/ai-clinical-doc/WardAssistantPatientWorkspace.vue'
import WardDailyNotePanel from '../components/ai-clinical-doc/WardDailyNotePanel.vue'
import WardTodoBoardPane from '../components/ai-clinical-doc/WardTodoBoardPane.vue'
import WardWorklistsPane from '../components/ai-clinical-doc/WardWorklistsPane.vue'
import {
  clearAllCockpitSessionStorage,
  useClinicalCockpitSession,
} from '../components/ai-clinical-doc/useClinicalCockpitSession'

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

const sourceListeners = new Set<() => void>()
function emitClinicalSourceChange() {
  sourceListeners.forEach((fn) => fn())
}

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

vi.mock('@/services/current-medical-record', () => ({
  loadCurrentMedicalRecord: vi.fn(),
}))

vi.mock('../semantic-rules/components/QCRecordCompareWorkbench.vue', () => ({
  __esModule: true,
  default: {
    name: 'QCRecordCompareWorkbench',
    props: {
      providedDocuments: {
        type: Array,
        default: () => [],
      },
    },
    template: '<div data-testid="stub-doc-workbench" :data-doc-count="providedDocuments.length" />',
  },
}))

vi.mock('@/utils/clinical-source', () => ({
  clinicalSourceForRequest: vi.fn(() => 'independent_cdm'),
  isClinicalSourceModeInitialized: vi.fn(() => true),
  onClinicalSourceChange: vi.fn((listener: () => void) => {
    sourceListeners.add(listener)
    return () => {
      sourceListeners.delete(listener)
    }
  }),
  syncPageClinicalSourceFromUrl: vi.fn(() => {
    emitClinicalSourceChange()
    return true
  }),
}))

vi.mock('@/services/ward-assistant-service', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/ward-assistant-service')>()
  return {
    ...actual,
    fetchWardRoster: vi.fn(),
    markWardViewed: vi.fn(),
    fetchWardCaseDynamics: vi.fn(),
    updateWardPatientState: vi.fn(),
    updateWardHandoverOrder: vi.fn(),
    fetchWardTodos: vi.fn(),
    createWardTodos: vi.fn(),
    patchWardTodo: vi.fn(),
    deleteWardTodo: vi.fn(),
    prepareWardDailyNote: vi.fn(),
    generateWardDailyNote: vi.fn(),
    rewriteWardDailyNote: vi.fn(),
    saveWardDailyNoteDraft: vi.fn(),
    fetchMorningWorklist: vi.fn(),
    fetchSbarWorklist: vi.fn(),
    fetchTomorrowWorklist: vi.fn(),
  }
})

vi.mock('../components/WardRoundPanel.vue', () => ({
  __esModule: true,
  default: {
    name: 'WardRoundPanel',
    emits: ['mode-change'],
    template: '<div data-testid="stub-ward-round-panel" />',
  },
}))

vi.mock('../components/WardRoundTimelineCalendar.vue', () => ({
  __esModule: true,
  default: {
    name: 'WardRoundTimelineCalendar',
    template: '<div data-testid="stub-timeline-calendar" />',
  },
}))

const PATIENT_A: WardRosterPatient = {
  institute_id: 'INST-1',
  patient_id: 'P-1',
  visit_id: 'V-101',
  name: '合成患者张甲',
  sex: '男',
  age: 68,
  department: '普外科',
  bed_no: '12',
  diagnosis: '乙状结肠术后',
  admission_days: 8,
  post_op_days: 3,
  is_starred: true,
  is_priority: true,
  personal_memo: '15:00 家属谈话',
  shift_handover_note: '夜班关注复查血钾',
  shift_included: true,
  shift_sort_order: 10,
  last_viewed_at: null,
  has_unread: true,
  new_report_count: 2,
  new_consultation_count: 1,
  new_critical_count: 1,
  late_sync_count: 1,
  latest_clinical_time: '2026-12-27T07:12:00',
  latest_sync_time: '2026-12-27T07:15:00',
  open_todo_count: 2,
}

const PATIENT_B_EMPTY_BED: WardRosterPatient = {
  institute_id: 'INST-1',
  patient_id: 'P-2',
  visit_id: 'V-102',
  name: '合成患者李乙',
  sex: '女',
  age: 54,
  department: '普外科',
  bed_no: '',
  diagnosis: '胆总管结石伴胆管炎',
  admission_days: 4,
  post_op_days: null,
  is_starred: false,
  is_priority: false,
  personal_memo: '',
  shift_handover_note: '',
  shift_included: true,
  shift_sort_order: 20,
  last_viewed_at: null,
  has_unread: false,
  new_report_count: 0,
  new_consultation_count: 1,
  new_critical_count: 0,
  late_sync_count: 0,
  latest_clinical_time: '2026-12-27T07:45:00',
  latest_sync_time: '2026-12-27T07:48:00',
  open_todo_count: 1,
}

const BASE_ROSTER_OK: WardRosterResponse = {
  scope_title: '我的在院患者',
  clinical_source_id: 'independent_cdm',
  window: 'since_last',
  window_start: '2026-12-26T17:40:00',
  window_end: '2026-12-27T08:00:00',
  last_viewed_at: '2026-12-26T17:40:00',
  data_updated_at: '2026-12-27T08:00:00',
  signal_status: 'ok',
  unavailable_sources: [],
  metric_availability: {
    new_report: true,
    new_consultation: true,
    new_critical: true,
    post_op: true,
  },
  summary: {
    new_report_count: 2,
    new_consultation_count: 2,
    new_critical_count: 1,
    post_op_count: 1,
    total_inpatients: 2,
    starred_count: 1,
  },
  truncated: false,
  total_authorized: 2,
  cap: 200,
  patients: [PATIENT_A, PATIENT_B_EMPTY_BED],
}

const BASE_TODOS: WardTodoListResponse = {
  hospital_today: '2026-12-27',
  counts: {
    open_all: 3,
    overdue: 1,
    today: 1,
    tomorrow: 1,
    done: 0,
  },
  items: [
    {
      todo_id: 'td-overdue',
      institute_id: 'INST-1',
      patient_id: 'P-2',
      visit_id: 'V-102',
      patient_name: '合成患者李乙',
      bed_no: '',
      category: 'consult',
      source_type: 'manual',
      content: '落实消化内科 ERCP 禁食水准备',
      due_date: '2026-12-26',
      due_bucket: 'overdue',
      status: 'open',
      completed_at: null,
      created_at: '2026-12-26T09:00:00',
      updated_at: '2026-12-26T09:00:00',
    },
    {
      todo_id: 'td-today',
      institute_id: 'INST-1',
      patient_id: 'P-1',
      visit_id: 'V-101',
      patient_name: '合成患者张甲',
      bed_no: '12',
      category: 'review',
      source_type: 'daily_note_plan',
      content: '20:00 复查血钾',
      due_date: '2026-12-27',
      due_bucket: 'today',
      status: 'open',
      completed_at: null,
      created_at: '2026-12-27T08:00:00',
      updated_at: '2026-12-27T08:00:00',
    },
    {
      todo_id: 'td-tomorrow',
      institute_id: 'INST-1',
      patient_id: 'P-1',
      visit_id: 'V-101',
      patient_name: '合成患者张甲',
      bed_no: '12',
      category: 'discharge',
      source_type: 'manual',
      content: '评估腹腔引流拔管',
      due_date: '2026-12-28',
      due_bucket: 'tomorrow',
      status: 'open',
      completed_at: null,
      created_at: '2026-12-27T08:00:00',
      updated_at: '2026-12-27T08:00:00',
    },
  ],
}

const SAMPLE_DRAFT: WardDailyNoteDraft = {
  draft_id: 'draft-1',
  note_type: 'daily_course',
  note_date: '2026-12-27',
  revision: 1,
  selected_source_ids: ['S1', 'S2'],
  doctor_supplement: '昨夜已排气，腹软无压痛。',
  draft_title: '2026-12-27 日常病程记录',
  draft_text: '患者术后第3天，昨夜已排气，腹软无压痛。\n今晨急诊生化示血钾 2.7 mmol/L，已开立静脉补钾医嘱。',
  paragraphs: [
    {
      text: '患者术后第3天，昨夜已排气，腹软无压痛。',
      citation_ids: ['S1'],
      needs_verify: false,
      verify_reason: '',
    },
    {
      text: '今晨急诊生化示血钾 2.7 mmol/L，已开立静脉补钾医嘱。',
      citation_ids: ['S2'],
      needs_verify: true,
      verify_reason: '实际给药执行以护理记录为准',
    },
  ],
  citations: [
    {
      source_id: 'S1',
      index: 1,
      title: '急诊生化',
      category_label: '危急值',
      time: '2026-12-27T07:12:00',
      snippet: '血钾 2.7 mmol/L（危急低值）',
      document_id: 'DOC-LAB-1',
      table: 'crisis_value_record',
    },
    {
      source_id: 'S2',
      index: 2,
      title: '补钾医嘱',
      category_label: '新增医嘱',
      time: '2026-12-27T08:05:00',
      snippet: '10%氯化钾 15mL 静滴（已开立）',
      document_id: 'DOC-ORD-1',
      table: 'drug_order',
    },
  ],
  extracted_plans: [
    {
      content: '明日复查电解质（复测血钾）',
      category: 'review',
      suggested_due_date: '2026-12-28',
    },
  ],
  quality_checks: {
    invalid_citations_removed: [],
    order_execution_warnings: ['仅见开立医嘱，实际执行以护理记录为准'],
    copy_similarity_ratio: 0.18,
    copy_sentence_coverage: 0.12,
    copy_warning: false,
    relative_date_warnings: [],
    fabricated_vitals_warnings: [],
  },
}

const mounted: VueWrapper[] = []

function track<T extends VueWrapper>(w: T): T {
  mounted.push(w)
  return w
}

describe('AI 临床文书 · 管床助手 V1.1 全面回归单测', () => {
  beforeEach(() => {
    routeState.path = '/workstation-v5/ai-clinical-doc'
    routeState.query = {}
    routerPushMock.mockClear()
    sourceListeners.clear()
    vi.mocked(ensureClinicalSourceModeInitialized).mockResolvedValue(undefined)
    vi.mocked(clinicalSourceForRequest).mockReturnValue('independent_cdm')
    vi.mocked(loadCurrentMedicalRecord).mockResolvedValue({
      success: true,
      data: {
        documents: [
          {
            document_id: 'DOC-1',
            document_type: 'progress_note',
            title: '2026-12-27 病程记录',
            content: '原文内容',
          },
        ],
      },
    } as never)
    vi.mocked(fetchWardRoster).mockResolvedValue(BASE_ROSTER_OK)
    vi.mocked(fetchWardTodos).mockResolvedValue(BASE_TODOS)
    vi.mocked(markWardViewed).mockResolvedValue({ scope: 'global', last_viewed_at: '2026-12-27T09:00:00' })
    vi.mocked(fetchWardCaseDynamics).mockResolvedValue({
      case_ref: { institute_id: 'INST-1', patient_id: 'P-1', visit_id: 'V-101' },
      window: 'since_last',
      window_start: '2026-12-26T17:40:00',
      window_end: '2026-12-27T08:00:00',
      signal_status: 'ok',
      unavailable_sources: [],
      source_status: [],
      items: [],
    })
    vi.mocked(prepareWardDailyNote).mockResolvedValue({
      case_ref: { institute_id: 'INST-1', patient_id: 'P-1', visit_id: 'V-101' },
      note_type: 'daily_course',
      note_date: '2026-12-27',
      has_structured_vitals: false,
      sources: [
        {
          source_id: 'S1',
          citation_index: 1,
          category: 'critical',
          category_label: '危急值',
          title: '急诊生化',
          snippet: '血钾 2.7 mmol/L（危急低值）',
          time: '2026-12-27T07:12:00',
          table: 'crisis_value_record',
          default_selected: true,
        },
        {
          source_id: 'S2',
          citation_index: 2,
          category: 'order',
          category_label: '新增医嘱',
          title: '补钾医嘱',
          snippet: '10%氯化钾 15mL 静滴（已开立）',
          time: '2026-12-27T08:05:00',
          table: 'drug_order',
          default_selected: true,
        },
      ],
      senior_round_availability: {
        found: false,
        physician_name: '',
        physician_title: '',
        record_time: '',
        excerpt: '',
      },
      draft: null,
    })
  })

  afterEach(() => {
    while (mounted.length) mounted.pop()?.unmount()
    vi.clearAllMocks()
  })

  it('分源降级（仅会诊可用反例）：仅会诊显示真实计数，报告/危急值/术后诚实渲染暂不可用，绝不显示假 0；空床号展示床号未同步', async () => {
    vi.mocked(fetchWardRoster).mockResolvedValueOnce({
      ...BASE_ROSTER_OK,
      signal_status: 'partial',
      unavailable_sources: ['检验报告', '危急值记录', '手术记录'],
      metric_availability: {
        new_report: false,
        new_consultation: true,
        new_critical: false,
        post_op: false,
      },
      summary: {
        new_report_count: null,
        new_consultation_count: 1,
        new_critical_count: null,
        post_op_count: null,
        total_inpatients: 2,
        starred_count: 1,
      },
      patients: [
        { ...PATIENT_A, new_report_count: null, new_consultation_count: 1, new_critical_count: null, post_op_days: null },
        { ...PATIENT_B_EMPTY_BED, new_report_count: null, new_consultation_count: 0, new_critical_count: null, post_op_days: null },
      ],
    })

    const wrapper = track(mount(AiClinicalDocWorkspaceView))
    await flushPromises()

    expect(wrapper.get('[data-testid="wa-kpi-consults"]').text()).toContain('1例')
    expect(wrapper.get('[data-testid="wa-kpi-reports"]').text()).toContain('暂不可用')
    expect(wrapper.get('[data-testid="wa-kpi-reports"]').text()).not.toContain('0份')
    expect(wrapper.get('[data-testid="wa-kpi-criticals"]').text()).toContain('暂不可用')
    expect(wrapper.get('[data-testid="wa-kpi-postop"]').text()).toContain('暂不可用')
    expect(wrapper.get('[data-testid="wa-sync-banner"]').text()).toContain('部分来源不可用')

    // 空床号诚实展示「床号未同步」
    expect(wrapper.get('[data-testid="wa-roster-bed-V-102"]').text()).toContain('床号')
    expect(wrapper.get('[data-testid="wa-roster-bed-V-102"]').text()).toContain('未同步')

    // IME 输入中文搜索时只过滤列表，不重挂载搜索输入框
    const searchEl = wrapper.get('[data-testid="wa-roster-search"]')
    const domInputBefore = searchEl.element
    await searchEl.trigger('compositionstart')
    await searchEl.setValue('李乙')
    await searchEl.trigger('compositionend')
    await flushPromises()
    expect(wrapper.get('[data-testid="wa-roster-search"]').element).toBe(domInputBefore)
    expect(wrapper.find('[data-testid="wa-roster-row-V-102"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="wa-roster-row-V-101"]').exists()).toBe(false)
  })

  it('上级医师查房门禁：无当日真实记录时禁用生成，填报医师与意见后解锁；语音按钮禁用', async () => {
    vi.mocked(generateWardDailyNote).mockResolvedValueOnce({
      ...SAMPLE_DRAFT,
      note_type: 'senior_round',
      draft_title: '2026-12-27 陈主任查房记录',
    })

    const wrapper = track(
      mount(WardDailyNotePanel, {
        props: { patient: PATIENT_A },
      }),
    )
    await flushPromises()

    // 语音输入规划中按钮必须禁用
    expect(wrapper.get('[data-testid="wa-voice-disabled-btn"]').attributes('disabled')).toBeDefined()

    // 切换到上级医师查房记录（当日无 CDM 查房记录）
    await wrapper.get('[data-testid="wa-note-type-senior"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="wa-senior-gate-box"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="wa-generate-note-btn"]').attributes('disabled')).toBeDefined()

    // 仅填医师姓名仍保持禁用
    await wrapper.get('[data-testid="wa-senior-name-input"]').setValue('陈主任医师')
    expect(wrapper.get('[data-testid="wa-generate-note-btn"]').attributes('disabled')).toBeDefined()

    // 补全上级核心意见后解锁并可生成
    await wrapper.get('[data-testid="wa-senior-opinion-input"]').setValue('同意补钾并明日复查电解质')
    expect(wrapper.get('[data-testid="wa-generate-note-btn"]').attributes('disabled')).toBeUndefined()

    await wrapper.get('[data-testid="wa-generate-note-btn"]').trigger('click')
    await flushPromises()

    expect(generateWardDailyNote).toHaveBeenCalledWith(
      expect.objectContaining({
        note_type: 'senior_round',
        senior_doctor_name: '陈主任医师',
        senior_doctor_opinion: '同意补钾并明日复查电解质',
      }),
      expect.anything(),
    )
  })

  it('今日病程草稿编辑防丢字 + 溯源证据查看 + 5 重巡检条 + 明日计划确认入待办 + 409 乐观锁冲突处理', async () => {
    vi.mocked(generateWardDailyNote).mockResolvedValueOnce(SAMPLE_DRAFT)
    vi.mocked(saveWardDailyNoteDraft)
      .mockResolvedValueOnce({ ...SAMPLE_DRAFT, revision: 2, draft_text: '医生手改内容：患者一般情况可。' })
      .mockRejectedValueOnce(new WardAssistantApiError('版本冲突', 409, 'ward_draft_revision_conflict'))
    vi.mocked(createWardTodos).mockResolvedValueOnce({
      items: [],
      created_count: 1,
      skipped_duplicate_count: 0,
    })

    const wrapper = track(
      mount(WardDailyNotePanel, {
        props: { patient: PATIENT_A },
      }),
    )
    await flushPromises()

    await wrapper.get('[data-testid="wa-generate-note-btn"]').trigger('click')
    await flushPromises()

    // 1. 点击角标查看原文依据
    await wrapper.get('[data-testid="wa-cite-S1"]').trigger('click')
    expect(wrapper.get('[data-testid="wa-citation-evidence"]').text()).toContain('血钾 2.7 mmol/L')

    // 2. 5 重巡检条展示
    expect(wrapper.get('[data-testid="wa-qc-copy"]').text()).toContain('18%')
    expect(wrapper.get('[data-testid="wa-qc-order-exec"]').text()).toContain('医嘱执行表述需核实')

    // 3. 切换至手动编辑 -> 输入手改内容 -> 切换回溯源视图 -> 再切回手动编辑，严禁丢字
    await wrapper.get('[data-testid="wa-draft-toggle-edit"]').trigger('click')
    const editor = wrapper.get('[data-testid="wa-draft-editor"]')
    await editor.setValue('医生手改内容：患者一般情况可。')
    await wrapper.get('[data-testid="wa-draft-save-btn"]').trigger('click')
    await flushPromises()
    expect(saveWardDailyNoteDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        expected_revision: 1,
        draft_text: '医生手改内容：患者一般情况可。',
      }),
    )

    // 切回溯源视图后保留已修改提示，再切回编辑态字数完整保留
    await wrapper.get('[data-testid="wa-draft-toggle-edit"]').trigger('click')
    expect(wrapper.find('[data-testid="wa-draft-manual-preserved-banner"]').exists()).toBe(true)
    await wrapper.get('[data-testid="wa-draft-toggle-edit"]').trigger('click')
    expect((wrapper.get('[data-testid="wa-draft-editor"]').element as HTMLTextAreaElement).value).toBe(
      '医生手改内容：患者一般情况可。',
    )

    // 触发 409 版本冲突时展示友好提示且保留编辑区手稿
    await wrapper.get('[data-testid="wa-draft-save-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="wa-note-action-error"]').text()).toContain('版本冲突')
    expect((wrapper.get('[data-testid="wa-draft-editor"]').element as HTMLTextAreaElement).value).toBe(
      '医生手改内容：患者一般情况可。',
    )

    // 4. 确认明日计划加入待办
    await wrapper.get('[data-testid="wa-add-plan-0"]').trigger('click')
    await flushPromises()
    expect(createWardTodos).toHaveBeenCalledWith([
      expect.objectContaining({
        content: '明日复查电解质（复测血钾）',
        source_type: 'daily_note_plan',
      }),
    ])
    expect(wrapper.get('[data-testid="wa-plan-row-0"]').text()).toContain('已加入待办')
    expect(wrapper.get('[data-testid="wa-plan-row-0"]').text()).not.toContain('已加入明日待办')
  })

  it('我的待办：逾期/今天/明天分组、手动勾选完成与一键延至明日', async () => {
    const wrapper = track(
      mount(WardTodoBoardPane, {
        props: {
          todos: BASE_TODOS.items,
          counts: BASE_TODOS.counts,
          patients: [PATIENT_A, PATIENT_B_EMPTY_BED],
          loading: false,
          error: '',
        },
      }),
    )

    expect(wrapper.get('[data-testid="wa-todo-count-open-all"]').text()).toBe('3')
    expect(wrapper.get('[data-testid="wa-todo-count-today-overdue"]').text()).toBe('2')
    expect(wrapper.get('[data-testid="wa-todo-count-tomorrow"]').text()).toBe('1')
    expect(wrapper.find('[data-testid="wa-todo-group-overdue"]').exists()).toBe(true)

    // 手动勾选完成
    await wrapper.get('[data-testid="wa-todo-check-td-today"]').trigger('change')
    expect(wrapper.emitted('toggle-done')?.[0]?.[0]).toMatchObject({ todo_id: 'td-today' })

    // 一键延至明日
    await wrapper.get('[data-testid="wa-todo-defer-td-overdue"]').trigger('click')
    expect(wrapper.emitted('defer-tomorrow')?.[0]?.[0]).toMatchObject({ todo_id: 'td-overdue' })
  })

  it('工作清单：早查房全源失败阻断空白表 + SBAR 调序与 R 栏内联编辑保存', async () => {
    vi.mocked(fetchMorningWorklist).mockResolvedValueOnce({
      title: '早查房工作清单',
      generated_at: '2026-12-27T08:00:00',
      signal_status: 'unavailable',
      unavailable_sources: ['检验报告', '危急值记录'],
      metric_availability: { new_report: false, new_consultation: false, new_critical: false, post_op: false },
      blocked: true,
      blocked_reason: '临床数据查询失败，阻断生成空白表',
      truncated: false,
      total_authorized: 0,
      cap: 200,
      rows: [],
      plain_text: '',
    })
    vi.mocked(fetchSbarWorklist).mockResolvedValueOnce({
      title: '值班交班清单（SBAR）',
      generated_at: '2026-12-27T08:00:00',
      signal_status: 'ok',
      unavailable_sources: [],
      items: [
        {
          institute_id: 'INST-1',
          patient_id: 'P-1',
          visit_id: 'V-101',
          bed_no: '12',
          name: '合成患者张甲',
          diagnosis: '乙状结肠术后',
          admission_days: 8,
          post_op_days: 3,
          shift_included: true,
          shift_sort_order: 10,
          situation: '12床 术后第3天',
          background: '乙状结肠术后',
          assessment: '血钾偏低',
          recommendation: '夜班关注复查血钾',
        },
        {
          institute_id: 'INST-1',
          patient_id: 'P-2',
          visit_id: 'V-102',
          bed_no: '',
          name: '合成患者李乙',
          diagnosis: '胆总管结石',
          admission_days: 4,
          post_op_days: null,
          shift_included: true,
          shift_sort_order: 20,
          situation: '未同步 住院第4天',
          background: '胆总管结石',
          assessment: '拟明日ERCP',
          recommendation: '',
        },
      ],
      plain_text: 'SBAR',
    })
    vi.mocked(updateWardHandoverOrder).mockResolvedValue({ updated: 2 })
    vi.mocked(updateWardPatientState).mockResolvedValue({
      institute_id: 'INST-1',
      patient_id: 'P-2',
      visit_id: 'V-102',
      is_starred: false,
      is_priority: false,
      personal_memo: '',
      shift_handover_note: '22:00 后禁食水',
      shift_included: true,
      shift_sort_order: 10,
      last_viewed_at: null,
      updated_at: '2026-12-27T08:10:00',
    })

    const wrapper = track(
      mount(WardWorklistsPane, {
        props: {
          patients: [PATIENT_A, PATIENT_B_EMPTY_BED],
          windowKind: 'since_last',
          sourceRevision: 0,
        },
      }),
    )
    await flushPromises()

    // 早查房 blocked=true 阻断空白列表并禁用复制/打印
    expect(wrapper.find('[data-testid="wa-morning-blocked-banner"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="wa-worklist-copy-btn"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="wa-worklist-print-btn"]').attributes('disabled')).toBeDefined()

    // 切到 SBAR：调序（把 V-102 上移到第一位）+ R 栏内联编辑保存
    await wrapper.get('[data-testid="wa-worklist-tab-sbar"]').trigger('click')
    await flushPromises()

    await wrapper.get('[data-testid="wa-sbar-up-V-102"]').trigger('click')
    await flushPromises()
    expect(updateWardHandoverOrder).toHaveBeenCalledWith([
      expect.objectContaining({ visit_id: 'V-102', shift_sort_order: 10 }),
      expect.objectContaining({ visit_id: 'V-101', shift_sort_order: 20 }),
    ])

    const rInput = wrapper.get('[data-testid="wa-sbar-r-V-102"]')
    await rInput.setValue('22:00 后禁食水')
    await rInput.trigger('blur')
    await flushPromises()
    expect(updateWardPatientState).toHaveBeenCalledWith(
      expect.objectContaining({
        visit_id: 'V-102',
        shift_handover_note: '22:00 后禁食水',
      }),
    )
  })

  it('切换临床数据源（onClinicalSourceChange）立即清空旧源花名册/待办/水位线缓存并拉取新源', async () => {
    let resolveNextRoster: ((v: WardRosterResponse) => void) | undefined
    vi.mocked(fetchWardRoster)
      .mockResolvedValueOnce(BASE_ROSTER_OK)
      .mockImplementationOnce(
        () =>
          new Promise<WardRosterResponse>((resolve) => {
            resolveNextRoster = resolve
          }),
      )
    vi.mocked(fetchWardTodos)
      .mockResolvedValueOnce(BASE_TODOS)
      .mockResolvedValueOnce({
        hospital_today: '2026-12-27',
        counts: { open_all: 0, overdue: 0, today: 0, tomorrow: 0, done: 0 },
        items: [],
      })

    const wrapper = track(mount(AiClinicalDocWorkspaceView))
    await flushPromises()

    expect(wrapper.text()).toContain('合成患者张甲')
    expect(wrapper.get('[data-testid="wa-top-tab-todo-count"]').text()).toBe('3')

    // 触发数据源切换 -> 必须立即清空旧源患者、待办计数与水位线，在新源返回前绝不残留旧源数据
    emitClinicalSourceChange()
    await flushPromises()

    expect(wrapper.text()).not.toContain('合成患者张甲')
    expect(wrapper.find('[data-testid="wa-top-tab-todo-count"]').exists()).toBe(false)

    // 新源返回不同患者
    resolveNextRoster?.({
      ...BASE_ROSTER_OK,
      clinical_source_id: 'legacy_pg',
      patients: [{ ...PATIENT_B_EMPTY_BED, visit_id: 'V-NEW-9', name: '新源患者丙' }],
      summary: { ...BASE_ROSTER_OK.summary, total_inpatients: 1 },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('新源患者丙')
    expect(wrapper.text()).not.toContain('合成患者张甲')
  })

  it('P0-1 历史回放门禁：WardRoundPanel 切入 replay 模式时禁用带入 MDT/出院记录与起草今日病程，切回 live 或换床解锁', async () => {
    const wrapper = track(
      mount(WardAssistantPatientWorkspace, {
        props: {
          patient: PATIENT_A,
          activeTab: 'brief',
          windowKind: 'since_last',
          signalStatus: 'ok',
          metricAvailability: BASE_ROSTER_OK.metric_availability,
        },
      }),
    )
    await flushPromises()

    expect(wrapper.get('[data-testid="wa-handoff-mdt-btn"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('[data-testid="wa-handoff-discharge-btn"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('[data-testid="wa-brief-to-daily-note-btn"]').attributes('disabled')).toBeUndefined()

    const stubPanel = wrapper.findComponent({ name: 'WardRoundPanel' })
    expect(stubPanel.exists()).toBe(true)
    stubPanel.vm.$emit('mode-change', 'replay')
    await flushPromises()

    expect(wrapper.get('[data-testid="wa-handoff-mdt-btn"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="wa-handoff-discharge-btn"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="wa-brief-to-daily-note-btn"]').attributes('disabled')).toBeDefined()

    // 切换患者后自动解锁
    await wrapper.setProps({ patient: PATIENT_B_EMPTY_BED })
    await flushPromises()
    expect(wrapper.get('[data-testid="wa-handoff-mdt-btn"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('[data-testid="wa-brief-to-daily-note-btn"]').attributes('disabled')).toBeUndefined()
  })

  it('P0-2 & P1-2：手改后局部改写不传旧 paragraphs 且携带医生补充/标题；刷新加载手改草稿仍展示已保留横幅', async () => {
    const manualSavedDraft: WardDailyNoteDraft = {
      ...SAMPLE_DRAFT,
      revision: 3,
      draft_text: '医生手改后保存的正文：今晨查房切口干燥。',
      // paragraphs 仍是 AI 旧版，与 draft_text 不同
    }
    vi.mocked(prepareWardDailyNote).mockResolvedValueOnce({
      case_ref: { institute_id: 'INST-1', patient_id: 'P-1', visit_id: 'V-101' },
      note_type: 'daily_course',
      note_date: '2026-12-27',
      has_structured_vitals: false,
      sources: [],
      senior_round_availability: {
        found: false,
        physician_name: '',
        physician_title: '',
        record_time: '',
        excerpt: '',
      },
      draft: manualSavedDraft,
    })
    vi.mocked(rewriteWardDailyNote).mockResolvedValueOnce({
      ...manualSavedDraft,
      revision: 4,
      draft_text: '精简改写后正文：切口干燥。',
      paragraphs: [
        { text: '精简改写后正文：切口干燥。', citation_ids: ['S1'], needs_verify: false, verify_reason: '' },
      ],
    })

    const wrapper = track(
      mount(WardDailyNotePanel, {
        props: { patient: PATIENT_A },
      }),
    )
    await flushPromises()

    // P1-2: 刷新后仍识别到 draft_text !== paragraphs，展示手改已保留提示
    expect(wrapper.find('[data-testid="wa-draft-manual-preserved-banner"]').exists()).toBe(true)

    // P0-2: 点击局部精简改写时，paragraphs 必须为 undefined（防覆盖手改），且带入完整字段
    await wrapper.get('[data-testid="wa-draft-rewrite-concise"]').trigger('click')
    await flushPromises()

    expect(rewriteWardDailyNote).toHaveBeenCalledWith(
      expect.objectContaining({
        draft_text: '医生手改后保存的正文：今晨查房切口干燥。',
        paragraphs: undefined,
        draft_title: manualSavedDraft.draft_title,
        doctor_supplement: manualSavedDraft.doctor_supplement,
        expected_revision: 3,
      }),
      expect.anything(),
    )
  })

  it('P0-3 并发竞态与 409 闭环：重生成带 expected_revision 且 409 显式提示刷新；切类型后迟到改写响应被丢弃', async () => {
    vi.mocked(prepareWardDailyNote)
      .mockResolvedValueOnce({
        case_ref: { institute_id: 'INST-1', patient_id: 'P-1', visit_id: 'V-101' },
        note_type: 'daily_course',
        note_date: '2026-12-27',
        has_structured_vitals: false,
        sources: [],
        senior_round_availability: {
          found: false,
          physician_name: '',
          physician_title: '',
          record_time: '',
          excerpt: '',
        },
        draft: SAMPLE_DRAFT,
      })
      .mockResolvedValueOnce({
        case_ref: { institute_id: 'INST-1', patient_id: 'P-1', visit_id: 'V-101' },
        note_type: 'senior_round',
        note_date: '2026-12-27',
        has_structured_vitals: false,
        sources: [],
        senior_round_availability: {
          found: true,
          physician_name: '陈主任',
          physician_title: '主任医师',
          record_time: '2026-12-27T08:30:00',
          excerpt: '继续补钾',
        },
        draft: null,
      })
    vi.mocked(generateWardDailyNote).mockRejectedValueOnce(
      new WardAssistantApiError('版本冲突', 409, 'ward_draft_revision_conflict'),
    )
    let resolveStaleRewrite: ((v: WardDailyNoteDraft) => void) | undefined
    vi.mocked(rewriteWardDailyNote).mockImplementationOnce(
      () =>
        new Promise<WardDailyNoteDraft>((resolve) => {
          resolveStaleRewrite = resolve
        }),
    )

    const wrapper = track(
      mount(WardDailyNotePanel, {
        props: { patient: PATIENT_A },
      }),
    )
    await flushPromises()

    // 1. 按新补充更新传入 expected_revision，遇到 409 显示重新加载按钮
    await wrapper.get('[data-testid="wa-generate-note-btn"]').trigger('click')
    await flushPromises()
    expect(generateWardDailyNote).toHaveBeenCalledWith(
      expect.objectContaining({ expected_revision: 1 }),
      expect.anything(),
    )
    expect(wrapper.get('[data-testid="wa-note-action-error"]').text()).toContain('重新加载最新草稿')

    // 2. 发起改写请求后立刻切到上级医师查房；迟到响应绝不污染新类型草稿
    await wrapper.get('[data-testid="wa-draft-rewrite-concise"]').trigger('click')
    await wrapper.get('[data-testid="wa-note-type-senior"]').trigger('click')
    await flushPromises()

    resolveStaleRewrite?.({
      ...SAMPLE_DRAFT,
      revision: 9,
      draft_text: '迟到的旧类型改写污染内容',
    })
    await flushPromises()
    expect(wrapper.text()).not.toContain('迟到的旧类型改写污染内容')
  })

  it('P1-1 & P1-3 工作清单闭环：取消星标患者交班显式传 include_all_starred=false；调序失败回滚；切源清空缓存；报错禁用复制', async () => {
    vi.mocked(fetchMorningWorklist)
      .mockRejectedValueOnce(new Error('网络异常'))
      .mockResolvedValueOnce({
        title: '早查房工作清单',
        generated_at: '2026-12-27T08:00:00',
        signal_status: 'ok',
        unavailable_sources: [],
        metric_availability: BASE_ROSTER_OK.metric_availability,
        blocked: false,
        blocked_reason: '',
        truncated: false,
        total_authorized: 1,
        cap: 200,
        rows: [],
        plain_text: 'morning',
      })
    vi.mocked(fetchSbarWorklist)
      .mockResolvedValueOnce({
        title: '值班交班清单（SBAR）',
        generated_at: '2026-12-27T08:00:00',
        signal_status: 'ok',
        unavailable_sources: [],
        items: [
          {
            institute_id: 'INST-1',
            patient_id: 'P-1',
            visit_id: 'V-101',
            bed_no: '12',
            name: '合成患者张甲',
            diagnosis: '乙状结肠术后',
            admission_days: 8,
            post_op_days: 3,
            shift_included: true,
            shift_sort_order: 10,
            situation: 'S1',
            background: 'B1',
            assessment: 'A1',
            recommendation: 'R1',
          },
          {
            institute_id: 'INST-1',
            patient_id: 'P-2',
            visit_id: 'V-102',
            bed_no: '',
            name: '合成患者李乙',
            diagnosis: '胆总管结石',
            admission_days: 4,
            post_op_days: null,
            shift_included: true,
            shift_sort_order: 20,
            situation: 'S2',
            background: 'B2',
            assessment: 'A2',
            recommendation: 'R2',
          },
        ],
        plain_text: 'sbar-1',
      })
      .mockResolvedValueOnce({
        title: '值班交班清单（SBAR）',
        generated_at: '2026-12-27T08:05:00',
        signal_status: 'ok',
        unavailable_sources: [],
        items: [
          {
            institute_id: 'INST-1',
            patient_id: 'P-2',
            visit_id: 'V-102',
            bed_no: '',
            name: '合成患者李乙',
            diagnosis: '胆总管结石',
            admission_days: 4,
            post_op_days: null,
            shift_included: true,
            shift_sort_order: 10,
            situation: 'S2',
            background: 'B2',
            assessment: 'A2',
            recommendation: 'R2',
          },
        ],
        plain_text: 'sbar-2',
      })
    vi.mocked(updateWardHandoverOrder)
      .mockRejectedValueOnce(new Error('调序保存失败'))
      .mockResolvedValueOnce({ updated: 2 })

    const wrapper = track(
      mount(WardWorklistsPane, {
        props: {
          patients: [PATIENT_A, PATIENT_B_EMPTY_BED],
          windowKind: 'since_last',
          sourceRevision: 0,
        },
      }),
    )
    await flushPromises()

    // 报错时必须禁用复制和打印
    expect(wrapper.find('[data-testid="wa-worklist-error"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="wa-worklist-copy-btn"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="wa-worklist-print-btn"]').attributes('disabled')).toBeDefined()

    // 切源清空旧状态并重新加载
    await wrapper.setProps({ sourceRevision: 1 })
    await flushPromises()
    expect(wrapper.find('[data-testid="wa-worklist-error"]').exists()).toBe(false)

    // 切到 SBAR
    await wrapper.get('[data-testid="wa-worklist-tab-sbar"]').trigger('click')
    await flushPromises()

    // 调序失败时回滚顺序（V-101 仍在首位）
    await wrapper.get('[data-testid="wa-sbar-up-V-102"]').trigger('click')
    await flushPromises()
    const cardsAfterFail = wrapper.findAll('[data-testid^="wa-sbar-card-"]')
    expect(cardsAfterFail[0].attributes('data-testid')).toBe('wa-sbar-card-V-101')

    // 取消星标患者 V-101 勾选：增量仅提交变更项（不重发未变更患者与其余未选患者），并以 include_all_starred: false 重拉
    const pickInput = wrapper.get('[data-testid="wa-sbar-pick-V-101"] input')
    await pickInput.trigger('change')
    await flushPromises()

    expect(updateWardHandoverOrder).toHaveBeenLastCalledWith([
      expect.objectContaining({ visit_id: 'V-101', shift_included: false }),
    ])
    expect(fetchSbarWorklist).toHaveBeenLastCalledWith(
      expect.objectContaining({ include_all_starred: false }),
      expect.anything(),
    )
    expect(wrapper.find('[data-testid="wa-sbar-card-V-101"]').exists()).toBe(false)
  })

  it('P1-5 R3 诚实降级：首屏加载中绝不闪现假 0；术后来源不可用时筛选“术后”诚实提示暂不可用', async () => {
    let resolvePendingRoster: ((v: WardRosterResponse) => void) | undefined
    vi.mocked(fetchWardRoster).mockImplementationOnce(
      () =>
        new Promise<WardRosterResponse>((resolve) => {
          resolvePendingRoster = resolve
        }),
    )

    const wrapper = track(mount(AiClinicalDocWorkspaceView))
    await flushPromises()

    // 首屏加载中：4 张 KPI 均显示加载中，绝不显示假 0
    expect(wrapper.get('[data-testid="wa-kpi-reports"]').text()).toContain('加载中')
    expect(wrapper.get('[data-testid="wa-kpi-reports"]').text()).not.toContain('0份')
    expect(wrapper.get('[data-testid="wa-kpi-postop"]').text()).toContain('加载中')
    expect(wrapper.get('[data-testid="wa-sync-banner"]').text()).not.toContain('共 0 人')

    // 返回 post_op=false 的 partial 响应后，点击“术后”筛选必须诚实提示术后来源暂不可用
    resolvePendingRoster?.({
      ...BASE_ROSTER_OK,
      signal_status: 'partial',
      unavailable_sources: ['手术记录'],
      metric_availability: {
        new_report: true,
        new_consultation: true,
        new_critical: true,
        post_op: false,
      },
      summary: {
        ...BASE_ROSTER_OK.summary,
        post_op_count: null,
      },
      patients: [
        { ...PATIENT_A, post_op_days: null },
        { ...PATIENT_B_EMPTY_BED, post_op_days: null },
      ],
    })
    await flushPromises()

    await wrapper.get('[data-testid="wa-roster-filter-post_op"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="wa-roster-empty"]').text()).toContain('术后来源暂不可用')
  })

  it('Round-2 P0 #1：同一患者二次打开原始病历不出现空抽屉，切源后清空文书缓存并重新拉取', async () => {
    const wrapper = track(
      mount(AiClinicalDocWorkspaceView, {
        global: {
          stubs: {
            ADrawer: {
              name: 'ADrawer',
              props: ['open'],
              emits: ['close'],
              template: '<div v-if="open" data-testid="stub-doc-drawer"><slot /></div>',
            },
          },
        },
      }),
    )
    await flushPromises()

    // 第 1 次点击「原始病历」
    await wrapper.get('[data-testid="wa-workspace-open-docs"]').trigger('click')
    await flushPromises()
    expect(loadCurrentMedicalRecord).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-testid="stub-doc-workbench"]').attributes('data-doc-count')).toBe('1')

    // 关闭抽屉后，同一患者第 2 次点击「原始病历」必须重新拉取，绝不展示空抽屉
    wrapper.findComponent({ name: 'ADrawer' }).vm.$emit('close')
    await flushPromises()
    await wrapper.get('[data-testid="wa-workspace-open-docs"]').trigger('click')
    await flushPromises()
    expect(loadCurrentMedicalRecord).toHaveBeenCalledTimes(2)
    expect(wrapper.get('[data-testid="stub-doc-workbench"]').attributes('data-doc-count')).toBe('1')

    // 切换临床数据源清空文书缓存后，再次打开仍重新拉取
    emitClinicalSourceChange()
    await flushPromises()
    await wrapper.get('[data-testid="wa-workspace-open-docs"]').trigger('click')
    await flushPromises()
    expect(loadCurrentMedicalRecord).toHaveBeenCalledTimes(3)
    expect(wrapper.get('[data-testid="stub-doc-workbench"]').attributes('data-doc-count')).toBe('1')
  })

  it('Round-2 P0 #2：800ms 防抖期内切临床源卸载或换床时，flushPendingDraftSaveSync 严格写入冻结的旧源与旧患者三键', async () => {
    vi.mocked(clinicalSourceForRequest).mockReturnValue('independent_cdm')
    vi.mocked(prepareWardDailyNote).mockResolvedValueOnce({
      case_ref: { institute_id: 'INST-1', patient_id: 'P-1', visit_id: 'V-101' },
      note_type: 'daily_course',
      note_date: '2026-12-27',
      has_structured_vitals: false,
      sources: [],
      senior_round_availability: {
        found: false,
        physician_name: '',
        physician_title: '',
        record_time: '',
        excerpt: '',
      },
      draft: SAMPLE_DRAFT,
    })
    vi.mocked(saveWardDailyNoteDraft).mockResolvedValue(SAMPLE_DRAFT)

    const wrapper = mount(WardDailyNotePanel, {
      props: { patient: PATIENT_A, sourceRevision: 0 },
    })
    await flushPromises()

    // 进入编辑态并输入未落盘手改（触发 800ms 防抖定时器）
    await wrapper.get('[data-testid="wa-draft-toggle-edit"]').trigger('click')
    await wrapper.get('[data-testid="wa-draft-editor"]').setValue('旧源旧床未落盘手稿')

    // 模拟全局临床源已切换至 legacy_pg，随后组件卸载（如切源/换床 :key 变更）
    vi.mocked(clinicalSourceForRequest).mockReturnValue('legacy_pg')
    wrapper.unmount()
    await flushPromises()

    expect(saveWardDailyNoteDraft).toHaveBeenCalledWith(
      expect.objectContaining({
        institute_id: 'INST-1',
        patient_id: 'P-1',
        visit_id: 'V-101',
        clinical_source_id: 'independent_cdm',
        draft_text: '旧源旧床未落盘手稿',
      }),
    )
  })

  it('R2 #3 待办防错写：原选中患者从列表消失或切换数据源时清空未提交待办与选中项，绝不错写给第一位且禁用提交', async () => {
    const wrapper = track(
      mount(WardTodoBoardPane, {
        props: {
          todos: BASE_TODOS.items,
          counts: BASE_TODOS.counts,
          patients: [PATIENT_A, PATIENT_B_EMPTY_BED],
          loading: false,
          error: '',
          sourceRevision: 0,
        },
      }),
    )

    // 1. 选中第二位患者李乙并输入未提交待办
    const selectEl = wrapper.get('[data-testid="wa-todo-patient-select"]')
    await selectEl.setValue('INST-1||P-2||V-102')
    const inputEl = wrapper.get('[data-testid="wa-todo-content-input"]')
    await inputEl.setValue('明日复查胆红素')
    expect(wrapper.get('[data-testid="wa-todo-add-btn"]').attributes('disabled')).toBeUndefined()

    // 2. 原选中患者李乙从当前列表消失（仅剩第一位患者张甲）
    await wrapper.setProps({ patients: [PATIENT_A] })
    await flushPromises()

    // 必须清空正文、清空选中患者、展示明确提醒并禁用提交按钮，绝不自动落到第一位患者
    expect((wrapper.get('[data-testid="wa-todo-content-input"]').element as HTMLInputElement).value).toBe('')
    expect((wrapper.get('[data-testid="wa-todo-patient-select"]').element as HTMLSelectElement).value).toBe('')
    expect(wrapper.get('[data-testid="wa-todo-reset-notice"]').text()).toContain(
      '原选中患者已不在当前列表或已切换数据源，已清空未提交待办，请重新选择患者',
    )
    expect(wrapper.get('[data-testid="wa-todo-add-btn"]').attributes('disabled')).toBeDefined()

    // 即使重新输入内容但未显式选择有效患者，提交按钮仍禁用且表单提交不会错写给第一位
    await wrapper.get('[data-testid="wa-todo-content-input"]').setValue('尝试无目标提交')
    expect(wrapper.get('[data-testid="wa-todo-add-btn"]').attributes('disabled')).toBeDefined()
    await wrapper.get('form.wa-todo-add').trigger('submit')
    expect(wrapper.emitted('create-todo')).toBeUndefined()

    // 3. 重新显式选中患者后输入待办，再触发切换临床数据源（sourceRevision 变化）
    await wrapper.get('[data-testid="wa-todo-patient-select"]').setValue('INST-1||P-1||V-101')
    await wrapper.get('[data-testid="wa-todo-content-input"]').setValue('切换数据源前草稿')
    expect(wrapper.find('[data-testid="wa-todo-reset-notice"]').exists()).toBe(false)

    await wrapper.setProps({ sourceRevision: 1, patients: [PATIENT_A] })
    await flushPromises()
    expect((wrapper.get('[data-testid="wa-todo-content-input"]').element as HTMLInputElement).value).toBe('')
    expect((wrapper.get('[data-testid="wa-todo-patient-select"]').element as HTMLSelectElement).value).toBe('')
    expect(wrapper.get('[data-testid="wa-todo-reset-notice"]').text()).toContain(
      '原选中患者已不在当前列表或已切换数据源，已清空未提交待办，请重新选择患者',
    )
    expect(wrapper.get('[data-testid="wa-todo-add-btn"]').attributes('disabled')).toBeDefined()
  })

  it('R2 #3 同三键跨源状态隔离：independent_cdm 与 legacy_pg 同三键严禁串用已核实（checkedIds）、星标与 MDT 暂存', async () => {
    setActivePinia(createPinia())
    clearAllCockpitSessionStorage()
    const auth = useAuthStore()
    vi.spyOn(ApiService, 'login').mockResolvedValue({ success: true, data: { access_token: 'tok' } } as never)
    vi.spyOn(ApiService, 'getCurrentUser').mockResolvedValue({
      success: true,
      data: { id: 'doc-r2', email: 'docr2@hospital.cn', display_name: '李医生' },
    } as never)
    await auth.signIn('docr2@hospital.cn', 'pw')

    const sameCaseKey = '["INST-1","P-1","V-101"]'
    vi.mocked(clinicalSourceForRequest).mockReturnValue('independent_cdm')
    const session = useClinicalCockpitSession()

    session.toggleStar(sameCaseKey)
    session.togglePlanVerified(sameCaseKey, 'plan-check-01')
    session.stageMdtPoints(sameCaseKey, ['独立库 MDT 讨论点'])
    expect(session.isStarred(sameCaseKey)).toBe(true)
    expect(session.getVerifiedPlanIds(sameCaseKey)).toEqual(['plan-check-01'])

    // 切换至 legacy_pg 后，同一三键绝不可继承 independent_cdm 的已核实、星标与 MDT 暂存
    vi.mocked(clinicalSourceForRequest).mockReturnValue('legacy_pg')
    emitClinicalSourceChange()
    expect(session.isStarred(sameCaseKey)).toBe(false)
    expect(session.getVerifiedPlanIds(sameCaseKey)).toEqual([])
    expect(session.consumeMdtPoints(sameCaseKey)).toEqual([])

    // 在 legacy_pg 独立勾选后切回 independent_cdm，双方状态各自严格隔离
    session.togglePlanVerified(sameCaseKey, 'legacy-check-99')
    expect(session.getVerifiedPlanIds(sameCaseKey)).toEqual(['legacy-check-99'])

    vi.mocked(clinicalSourceForRequest).mockReturnValue('independent_cdm')
    emitClinicalSourceChange()
    expect(session.getVerifiedPlanIds(sameCaseKey)).toEqual(['plan-check-01'])
    expect(session.getVerifiedPlanIds(sameCaseKey)).not.toContain('legacy-check-99')
    clearAllCockpitSessionStorage()
  })

  it('R2 #4 & #5 去除绝对保证文案：五项辅助核对使用谨慎表述，绝不出现“未见编造体征”“医嘱未写成已执行”“绝不会被编造”', async () => {
    vi.mocked(generateWardDailyNote).mockResolvedValueOnce({
      ...SAMPLE_DRAFT,
      quality_checks: {
        invalid_citations_removed: [],
        order_execution_warnings: [],
        copy_similarity_ratio: 0.1,
        copy_sentence_coverage: 0.1,
        copy_warning: false,
        relative_date_warnings: [],
        fabricated_vitals_warnings: [],
      },
    })

    const wrapper = track(
      mount(WardDailyNotePanel, {
        props: { patient: PATIENT_A },
      }),
    )
    await flushPromises()

    expect(wrapper.text()).not.toContain('绝不会被编造')
    expect(wrapper.text()).not.toContain('缺失体征绝不虚构')

    await wrapper.get('[data-testid="wa-generate-note-btn"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="wa-qc-vitals"]').text()).toContain('体征数值基础核对通过（仍须医师复核）')
    expect(wrapper.get('[data-testid="wa-qc-vitals"]').text()).not.toContain('未见编造体征')
    expect(wrapper.get('[data-testid="wa-qc-order-exec"]').text()).toContain(
      '未检出无依据的已执行表述（执行情况以护理单为准）',
    )
    expect(wrapper.get('[data-testid="wa-qc-order-exec"]').text()).not.toContain('医嘱未写成已执行')
  })

  it('R2 #6 稳定取材 ID + display_label 角标 + 透传 expected_catalog_version + 409 material_catalog_changed 保留医生补充并刷新取材', async () => {
    const stableLabId = 'lab:labtest_item_report:REC-LAB-1:a1b2c3d4'
    const stableSeniorId = 'senior:senior_round:REC-SR-2:e5f60718'
    vi.mocked(prepareWardDailyNote)
      .mockResolvedValueOnce({
        case_ref: { institute_id: 'INST-1', patient_id: 'P-1', visit_id: 'V-101' },
        note_type: 'daily_course',
        note_date: '2026-12-27',
        catalog_version: 'cat-v1',
        has_structured_vitals: false,
        sources: [
          {
            source_id: stableLabId,
            citation_index: 1,
            display_index: 1,
            display_label: '[1]',
            category: 'lab',
            category_label: '检验报告',
            title: '电解质复查',
            snippet: '血钾 3.1 mmol/L',
            time: '2026-12-27T07:12:00',
            table: 'labtest_item_report',
            default_selected: true,
          },
        ],
        senior_round_availability: { found: false, physician_name: '', physician_title: '', record_time: '', excerpt: '' },
        draft: null,
      })
      .mockResolvedValueOnce({
        case_ref: { institute_id: 'INST-1', patient_id: 'P-1', visit_id: 'V-101' },
        note_type: 'daily_course',
        note_date: '2026-12-27',
        catalog_version: 'cat-v2',
        has_structured_vitals: false,
        sources: [
          {
            source_id: stableSeniorId,
            citation_index: 1,
            display_index: 1,
            display_label: '[1]',
            category: 'senior',
            category_label: '上级查房',
            title: '新增当日主任查房',
            snippet: '主任医师查房：继续补钾',
            time: '2026-12-27T08:30:00',
            table: 'senior_round',
            default_selected: true,
          },
          {
            source_id: stableLabId,
            citation_index: 2,
            display_index: 2,
            display_label: '[2]',
            category: 'lab',
            category_label: '检验报告',
            title: '电解质复查',
            snippet: '血钾 3.1 mmol/L',
            time: '2026-12-27T07:12:00',
            table: 'labtest_item_report',
            default_selected: true,
          },
        ],
        senior_round_availability: { found: true, physician_name: '陈主任', physician_title: '主任医师', record_time: '2026-12-27T08:30:00', excerpt: '继续补钾' },
        draft: null,
      })

    vi.mocked(generateWardDailyNote).mockRejectedValueOnce(
      new WardAssistantApiError('取材目录已变更', 409, 'material_catalog_changed'),
    )

    const wrapper = track(
      mount(WardDailyNotePanel, {
        props: { patient: PATIENT_A },
      }),
    )
    await flushPromises()

    // 展示角标使用 display_label（[1]），选中键按稳定 source_id
    expect(wrapper.get(`[data-testid="wa-note-src-${stableLabId}"]`).text()).toContain('[1]')

    // 医生手写补充
    await wrapper.get('[data-testid="wa-doctor-supplement"]').setValue('患者今晨诉切口轻微隐痛，无发热。')

    // 点击生成 -> 透传 expected_catalog_version: 'cat-v1' -> 返回 409 material_catalog_changed
    await wrapper.get('[data-testid="wa-generate-note-btn"]').trigger('click')
    await flushPromises()

    expect(generateWardDailyNote).toHaveBeenCalledWith(
      expect.objectContaining({
        expected_catalog_version: 'cat-v1',
        selected_source_ids: [stableLabId],
      }),
      expect.anything(),
    )
    // 弹出醒目提示 + 自动刷新取材清单 + 完整保留医生手写补充不丢字
    expect(wrapper.get('[data-testid="wa-material-changed-banner"]').text()).toContain(
      '病历材料已更新，请重新核对勾选取材后再生成',
    )
    expect(wrapper.find(`[data-testid="wa-note-src-${stableSeniorId}"]`).exists()).toBe(true)
    expect(wrapper.get(`[data-testid="wa-note-src-${stableLabId}"]`).text()).toContain('[2]')
    expect((wrapper.get('[data-testid="wa-doctor-supplement"]').element as HTMLTextAreaElement).value).toBe(
      '患者今晨诉切口轻微隐痛，无发热。',
    )
  })

  it('R2 #10 明日计划空日期自选：suggested_due_date 为 null 时显示日期输入框，未选日期禁用确认，选定后按医生所选日期入待办', async () => {
    vi.mocked(generateWardDailyNote).mockResolvedValueOnce({
      ...SAMPLE_DRAFT,
      extracted_plans: [
        {
          content: '复查腹部超声评估积液',
          category: 'review',
          suggested_due_date: null,
          needs_date_confirmation: true,
        },
      ],
    })
    vi.mocked(createWardTodos).mockResolvedValueOnce({
      items: [],
      created_count: 1,
      skipped_duplicate_count: 0,
    })

    const wrapper = track(
      mount(WardDailyNotePanel, {
        props: { patient: PATIENT_A },
      }),
    )
    await flushPromises()

    await wrapper.get('[data-testid="wa-generate-note-btn"]').trigger('click')
    await flushPromises()

    const dateInput = wrapper.get('[data-testid="wa-plan-date-0"]')
    const addBtn = wrapper.get('[data-testid="wa-add-plan-0"]')
    expect(addBtn.attributes('disabled')).toBeDefined()

    // 医生自选日期后按钮解锁，提交携带选定日期
    await dateInput.setValue('2026-12-30')
    expect(addBtn.attributes('disabled')).toBeUndefined()

    await addBtn.trigger('click')
    await flushPromises()
    expect(createWardTodos).toHaveBeenCalledWith([
      expect.objectContaining({
        content: '复查腹部超声评估积液',
        due_date: '2026-12-30',
        source_type: 'daily_note_plan',
      }),
    ])
  })

  it('R2 #8 & #10 SBAR 4 条待办折叠/展开与 100% 完整复制打印 + truncated 提示 + 明日清单候选分区确认加入', async () => {
    const writeTextMock = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: writeTextMock },
      configurable: true,
    })

    vi.mocked(fetchMorningWorklist).mockResolvedValue({
      title: '早查房工作清单',
      generated_at: '2026-12-27T08:00:00',
      signal_status: 'ok',
      unavailable_sources: [],
      metric_availability: BASE_ROSTER_OK.metric_availability,
      blocked: false,
      blocked_reason: '',
      truncated: false,
      total_authorized: 1,
      cap: 200,
      rows: [],
      plain_text: 'morning',
    })
    vi.mocked(fetchSbarWorklist).mockResolvedValueOnce({
      title: '值班交班清单（SBAR）',
      generated_at: '2026-12-27T08:00:00',
      signal_status: 'ok',
      unavailable_sources: [],
      truncated: true,
      total_authorized: 201,
      cap: 200,
      items: [
        {
          institute_id: 'INST-1',
          patient_id: 'P-1',
          visit_id: 'V-101',
          bed_no: '12',
          name: '合成患者张甲',
          diagnosis: '肺炎',
          admission_days: 8,
          post_op_days: 3,
          shift_included: true,
          shift_sort_order: 10,
          situation: '12床 肺炎',
          background: '呼吸内科',
          assessment: '新报告 1 份；未完成待办：待办一复查血钾；待办二复查血常规；待办三床旁胸片；待办四评估拔管',
          open_todos: ['待办一复查血钾', '待办二复查血常规', '待办三床旁胸片', '待办四评估拔管'],
          recommendation: '关注氧合',
        },
      ],
      plain_text: 'SBAR-FULL',
    })
    vi.mocked(fetchTomorrowWorklist).mockResolvedValue({
      title: '明日工作清单',
      target_date: '2026-12-28',
      generated_at: '2026-12-27T08:00:00',
      total_count: 1,
      groups: [
        {
          category: 'review',
          category_label: '计划复查',
          items: [BASE_TODOS.items[2]],
        },
      ],
      candidates: [
        {
          candidate_id: 'cand-1',
          institute_id: 'INST-1',
          patient_id: 'P-2',
          visit_id: 'V-102',
          patient_name: '合成患者李乙',
          bed_no: '',
          category: 'pending_report',
          category_label: '待回报告',
          content: '跟进 MRCP 影像报告回传',
          source_type: 'pending_report',
          evidence_label: '已开立检查待回报告',
          due_date: '2026-12-28',
          is_candidate: true,
        },
      ],
      plain_text: 'TOMORROW',
    })
    vi.mocked(createWardTodos).mockResolvedValueOnce({
      items: [],
      created_count: 1,
      skipped_duplicate_count: 0,
    })

    const wrapper = track(
      mount(WardWorklistsPane, {
        props: {
          patients: [PATIENT_A, PATIENT_B_EMPTY_BED],
          windowKind: 'since_last',
          sourceRevision: 0,
        },
      }),
    )
    await flushPromises()

    // 切到 SBAR
    await wrapper.get('[data-testid="wa-worklist-tab-sbar"]').trigger('click')
    await flushPromises()

    // 展示 truncated 截断提示
    expect(wrapper.get('[data-testid="wa-sbar-truncated-banner"]').text()).toContain('201')

    // 默认折叠展示前 3 条，打印容器完整保留全部 4 条，复制也 100% 完整输出全部 4 条
    expect(wrapper.findAll('[data-testid="wa-sbar-todos-V-101"] li')).toHaveLength(3)
    expect(wrapper.get('[data-testid="wa-sbar-todos-print-V-101"]').text()).toContain('待办四评估拔管')
    expect(wrapper.get('[data-testid="wa-sbar-todos-toggle-V-101"]').text()).toContain('展开全部 4 条')

    await wrapper.get('[data-testid="wa-worklist-copy-btn"]').trigger('click')
    await flushPromises()
    expect(writeTextMock).toHaveBeenCalledTimes(1)
    const copiedText = String(writeTextMock.mock.calls[0][0])
    expect(copiedText).toContain('待办一复查血钾')
    expect(copiedText).toContain('待办二复查血常规')
    expect(copiedText).toContain('待办三床旁胸片')
    expect(copiedText).toContain('待办四评估拔管')

    // 点击展开全部 4 条
    await wrapper.get('[data-testid="wa-sbar-todos-toggle-V-101"]').trigger('click')
    expect(wrapper.findAll('[data-testid="wa-sbar-todos-V-101"] li')).toHaveLength(4)

    // 切到明日清单：医生已确认待办与系统候选事项严格分区，候选提供一键确认加入待办
    await wrapper.get('[data-testid="wa-worklist-tab-tomorrow"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="wa-tomorrow-confirmed-section"]').text()).toContain('评估腹腔引流拔管')
    expect(wrapper.get('[data-testid="wa-tomorrow-confirmed-section"]').text()).not.toContain('跟进 MRCP 影像报告回传')
    expect(wrapper.get('[data-testid="wa-tomorrow-candidates-section"]').text()).toContain('跟进 MRCP 影像报告回传')

    await wrapper.get('[data-testid="wa-tomorrow-confirm-candidate-0"]').trigger('click')
    await flushPromises()
    expect(createWardTodos).toHaveBeenCalledWith([
      expect.objectContaining({
        visit_id: 'V-102',
        content: '跟进 MRCP 影像报告回传',
        category: 'pending_report',
        source_type: 'plan_tracking',
        due_date: '2026-12-28',
      }),
    ])
  })

  it('R2 现场空登记诚实提示：registration_empty_with_admissions 展示黄色提醒条，绝不显示“共 0 人”或“已确认共 0 名在院患者”', async () => {
    vi.mocked(fetchWardRoster).mockResolvedValueOnce({
      ...BASE_ROSTER_OK,
      patients: [],
      total_authorized: 0,
      summary: {
        ...BASE_ROSTER_OK.summary,
        total_inpatients: 0,
        starred_count: 0,
      },
      roster_coverage_status: 'registration_empty_with_admissions',
      roster_coverage_notice: '在院登记表为空，但存在入院记录，当前来源在院名单未完整覆盖，不能确认在院人数为 0。',
    })

    const wrapper = track(mount(AiClinicalDocWorkspaceView))
    await flushPromises()

    const syncBanner = wrapper.get('[data-testid="wa-sync-banner"]')
    expect(syncBanner.classes()).toContain('wa-banner--warning')
    expect(syncBanner.text()).toContain('在院登记表为空')
    expect(syncBanner.text()).not.toContain('共 0 人')
    expect(syncBanner.text()).not.toContain('已确认共 0 名在院患者')

    const rosterNotice = wrapper.get('[data-testid="wa-roster-coverage-notice"]')
    expect(rosterNotice.classes()).toContain('wa-banner--warning')
    expect(rosterNotice.text()).toContain('在院登记表为空')
    expect(wrapper.get('[data-testid="wa-roster-empty"]').text()).toContain('不可判定为 0 名在院患者')
  })

  it('R3 #4 超过 200 例交班勾选增量保存：第 201 例已入交班，再勾选列表内 1 人仅提交 1 条变更且不清除页外第 201 例', async () => {
    const patients200: WardRosterPatient[] = Array.from({ length: 200 }, (_, idx) => ({
      ...PATIENT_A,
      patient_id: `P-${idx + 1}`,
      visit_id: `V-${idx + 1}`,
      bed_no: `${idx + 1}`,
      name: `在院患者${idx + 1}`,
      is_starred: false,
      shift_included: false,
    }))
    const offPagePatient201 = {
      institute_id: 'INST-1',
      patient_id: 'P-201',
      visit_id: 'V-201',
      bed_no: '201',
      name: '页外第201位重症患者',
      diagnosis: '重症肺炎',
      admission_days: 10,
      post_op_days: null,
      shift_included: true,
      shift_sort_order: 10,
      situation: '201床 重症肺炎',
      background: '呼吸科',
      assessment: '危急值 1 条',
      recommendation: '密切监测氧合',
    }
    vi.mocked(fetchMorningWorklist).mockResolvedValue({
      title: '早查房工作清单',
      generated_at: '2026-12-27T08:00:00',
      signal_status: 'ok',
      unavailable_sources: [],
      metric_availability: BASE_ROSTER_OK.metric_availability,
      blocked: false,
      blocked_reason: '',
      truncated: true,
      total_authorized: 201,
      cap: 200,
      rows: [],
      plain_text: 'morning',
    })
    vi.mocked(fetchSbarWorklist)
      .mockResolvedValueOnce({
        title: '值班交班清单（SBAR）',
        generated_at: '2026-12-27T08:00:00',
        signal_status: 'ok',
        unavailable_sources: [],
        truncated: true,
        total_authorized: 201,
        cap: 200,
        items: [offPagePatient201],
        plain_text: 'SBAR-201-BEFORE',
      })
      .mockResolvedValueOnce({
        title: '值班交班清单（SBAR）',
        generated_at: '2026-12-27T08:01:00',
        signal_status: 'ok',
        unavailable_sources: [],
        truncated: true,
        total_authorized: 201,
        cap: 200,
        items: [
          offPagePatient201,
          {
            ...offPagePatient201,
            patient_id: 'P-1',
            visit_id: 'V-1',
            bed_no: '1',
            name: '在院患者1',
            shift_sort_order: 20,
          },
        ],
        plain_text: 'SBAR-201-AFTER',
      })
    vi.mocked(updateWardHandoverOrder).mockResolvedValue({ updated: 1 })

    const wrapper = track(
      mount(WardWorklistsPane, {
        props: {
          patients: patients200,
          windowKind: 'since_last',
          sourceRevision: 0,
        },
      }),
    )
    await flushPromises()
    await wrapper.get('[data-testid="wa-worklist-tab-sbar"]').trigger('click')
    await flushPromises()

    // 勾选 200 人列表中的第 1 人 -> 增量提交仅 1 条（绝非 201 条），且第 201 例保留
    await wrapper.get('[data-testid="wa-sbar-pick-V-1"] input').trigger('change')
    await flushPromises()

    const lastPayload = vi.mocked(updateWardHandoverOrder).mock.calls.at(-1)?.[0]
    expect(lastPayload).toHaveLength(1)
    expect(lastPayload?.[0]).toMatchObject({
      visit_id: 'V-1',
      shift_included: true,
      shift_sort_order: 20,
    })
    expect(wrapper.find('[data-testid="wa-sbar-card-V-201"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="wa-sbar-card-V-1"]').exists()).toBe(true)
  })

  it('R3 #2 计划确认文案：三天后计划确认后显示“已加入待办（实际日期）”，绝不显示“已加入明日待办”', async () => {
    vi.mocked(prepareWardDailyNote).mockResolvedValueOnce({
      case_ref: { institute_id: 'INST-1', patient_id: 'P-1', visit_id: 'V-101' },
      note_type: 'daily_course',
      note_date: '2026-12-28',
      has_structured_vitals: false,
      sources: [],
      senior_round_availability: {
        found: false,
        physician_name: '',
        physician_title: '',
        record_time: '',
        excerpt: '',
      },
      draft: {
        ...SAMPLE_DRAFT,
        extracted_plans: [
          {
            content: '三天后复查血常规及电解质',
            category: 'review',
            suggested_due_date: '2026-12-31',
            needs_date_confirmation: false,
          },
        ],
      },
    })
    vi.mocked(createWardTodos).mockResolvedValueOnce({
      items: [],
      created_count: 1,
      skipped_duplicate_count: 0,
    })

    const wrapper = track(
      mount(WardDailyNotePanel, {
        props: { patient: PATIENT_A },
      }),
    )
    await flushPromises()

    await wrapper.get('[data-testid="wa-add-plan-0"]').trigger('click')
    await flushPromises()

    const rowText = wrapper.get('[data-testid="wa-plan-row-0"]').text()
    expect(rowText).toContain('已加入待办（2026-12-31）')
    expect(rowText).not.toContain('已加入明日待办')
  })

  it('R3 工程隔离 #1：同路径切 source_id（临床源变更）时，即使两源存在相同三键患者也立即清空未提交待办草稿', async () => {
    const wrapper = track(
      mount(WardTodoBoardPane, {
        props: {
          todos: BASE_TODOS.items,
          counts: BASE_TODOS.counts,
          patients: [PATIENT_A],
          loading: false,
          error: '',
          sourceRevision: 0,
          clinicalSourceId: 'legacy_pg',
        },
      }),
    )
    await flushPromises()

    await wrapper.get('[data-testid="wa-todo-content-input"]').setValue('旧源未提交的血钾复查待办')
    expect((wrapper.get('[data-testid="wa-todo-content-input"]').element as HTMLInputElement).value).toBe(
      '旧源未提交的血钾复查待办',
    )

    // 模拟浏览器前进/后退切换 source_id：即使新源仍含相同三键 PATIENT_A，也必须清空旧草稿并提示重新选择
    await wrapper.setProps({ clinicalSourceId: 'independent_cdm', sourceRevision: 1 })
    await flushPromises()

    expect((wrapper.get('[data-testid="wa-todo-content-input"]').element as HTMLInputElement).value).toBe('')
    expect((wrapper.get('[data-testid="wa-todo-patient-select"]').element as HTMLSelectElement).value).toBe('')
    expect(wrapper.get('[data-testid="wa-todo-reset-notice"]').text()).toContain('已清空未提交待办')
  })

  it('R4 #4 SBAR 默认星标 A、B 调序为 B、A 后新增 C：本地同步 shift_included/shift_sort_order，增量仅发 C(30)，刷新保持 B、A、C', async () => {
    const patA: WardRosterPatient = {
      ...PATIENT_A,
      patient_id: 'P-A',
      visit_id: 'V-A',
      bed_no: '01',
      name: '星标患者A',
      is_starred: true,
      shift_included: false,
    }
    const patB: WardRosterPatient = {
      ...PATIENT_A,
      patient_id: 'P-B',
      visit_id: 'V-B',
      bed_no: '02',
      name: '星标患者B',
      is_starred: true,
      shift_included: false,
    }
    const patC: WardRosterPatient = {
      ...PATIENT_A,
      patient_id: 'P-C',
      visit_id: 'V-C',
      bed_no: '03',
      name: '新增患者C',
      is_starred: false,
      shift_included: false,
    }
    const makeSbarItem = (p: WardRosterPatient, included: boolean, order: number) => ({
      institute_id: p.institute_id,
      patient_id: p.patient_id,
      visit_id: p.visit_id,
      bed_no: p.bed_no,
      name: p.name,
      diagnosis: p.diagnosis,
      admission_days: p.admission_days,
      post_op_days: p.post_op_days,
      shift_included: included,
      shift_sort_order: order,
      situation: 'S',
      background: 'B',
      assessment: 'A',
      recommendation: '',
    })

    vi.mocked(fetchMorningWorklist).mockResolvedValue({
      title: '早查房工作清单',
      generated_at: '2026-12-28T08:00:00',
      signal_status: 'ok',
      unavailable_sources: [],
      metric_availability: BASE_ROSTER_OK.metric_availability,
      blocked: false,
      blocked_reason: '',
      truncated: false,
      total_authorized: 3,
      cap: 200,
      rows: [],
      plain_text: 'morning',
    })
    vi.mocked(fetchSbarWorklist)
      .mockResolvedValueOnce({
        title: '值班交班清单（SBAR）',
        generated_at: '2026-12-28T08:00:00',
        signal_status: 'ok',
        unavailable_sources: [],
        items: [makeSbarItem(patA, false, 1000), makeSbarItem(patB, false, 1000)],
        plain_text: 'SBAR-INIT',
      })
      .mockResolvedValueOnce({
        title: '值班交班清单（SBAR）',
        generated_at: '2026-12-28T08:01:00',
        signal_status: 'ok',
        unavailable_sources: [],
        items: [makeSbarItem(patB, true, 10), makeSbarItem(patA, true, 20), makeSbarItem(patC, true, 30)],
        plain_text: 'SBAR-BAC',
      })
    vi.mocked(updateWardHandoverOrder).mockResolvedValue({ updated: 2 })

    const wrapper = track(
      mount(WardWorklistsPane, {
        props: {
          patients: [patA, patB, patC],
          windowKind: 'since_last',
          sourceRevision: 0,
        },
      }),
    )
    await flushPromises()
    await wrapper.get('[data-testid="wa-worklist-tab-sbar"]').trigger('click')
    await flushPromises()

    // 1. 将默认星标 B 上移至第一位 -> 保存 B(true, 10), A(true, 20) 且本地同步更新
    await wrapper.get('[data-testid="wa-sbar-up-V-B"]').trigger('click')
    await flushPromises()
    expect(updateWardHandoverOrder).toHaveBeenLastCalledWith([
      expect.objectContaining({ visit_id: 'V-B', shift_included: true, shift_sort_order: 10 }),
      expect.objectContaining({ visit_id: 'V-A', shift_included: true, shift_sort_order: 20 }),
    ])

    // 2. 勾选新增患者 C -> 增量仅发 C(true, 30)，绝不重发 B/A 的旧序号 1000
    await wrapper.get('[data-testid="wa-sbar-pick-V-C"] input').trigger('change')
    await flushPromises()
    const secondPut = vi.mocked(updateWardHandoverOrder).mock.calls.at(-1)?.[0]
    expect(secondPut).toEqual([
      expect.objectContaining({ visit_id: 'V-C', shift_included: true, shift_sort_order: 30 }),
    ])

    // 3. 刷新后卡片顺序保持 B、A、C
    const cardIds = wrapper
      .findAll('[data-testid^="wa-sbar-card-"]')
      .map((el) => el.attributes('data-testid'))
    expect(cardIds).toEqual(['wa-sbar-card-V-B', 'wa-sbar-card-V-A', 'wa-sbar-card-V-C'])
  })

  it('静态红线守卫：CSS 零硬编码 hex / 零紫色 / 零旧变量；所有 .vue 文件严禁超过 1200 行且零原始 Emoji', () => {
    const css = readFileSync(resolve(currentDir, '../styles/ward-assistant.css'), 'utf8')
    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/)
    expect(css).not.toContain('--workstation-')
    expect(css).not.toMatch(/purple|violet|indigo/i)

    const vueFiles = [
      resolve(currentDir, '../AiClinicalDocWorkspaceView.vue'),
      resolve(currentDir, '../components/ai-clinical-doc/WardAssistantRosterPane.vue'),
      resolve(currentDir, '../components/ai-clinical-doc/WardAssistantPatientWorkspace.vue'),
      resolve(currentDir, '../components/ai-clinical-doc/WardDailyNotePanel.vue'),
      resolve(currentDir, '../components/ai-clinical-doc/WardCaseDynamicsPane.vue'),
      resolve(currentDir, '../components/ai-clinical-doc/WardTodoBoardPane.vue'),
      resolve(currentDir, '../components/ai-clinical-doc/WardWorklistsPane.vue'),
    ]
    for (const f of vueFiles) {
      const content = readFileSync(f, 'utf8')
      const lines = content.split(/\r?\n/).length
      expect(lines, `${f} exceeds 1200 lines (${lines})`).toBeLessThanOrEqual(1200)
      expect(content).not.toMatch(/businessAgent|qc-agent\/business|BusinessAgent/i)
      expect(content).not.toMatch(/[★☆📋📝🚨✅❌🔥🎉]/u)
      expect(content).not.toContain('\u26A0')
    }

    // 确认未使用未导入的死 mock（保 lint）
    expect(typeof deleteWardTodo).toBe('function')
    expect(typeof rewriteWardDailyNote).toBe('function')
    expect(typeof fetchTomorrowWorklist).toBe('function')
    expect(typeof patchWardTodo).toBe('function')
    expect(typeof markWardViewed).toBe('function')
    expect(typeof fetchWardCaseDynamics).toBe('function')
  })
})
