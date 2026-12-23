import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { reactive } from 'vue'
import Workstation from '../PatientDoctorWorkstationView.vue'
import WardRoundPanel from '../components/WardRoundPanel.vue'
import type { RoundBrief, RoundFact } from '@/services/ward-round-service'

const { get, post, routeState, mockIdentityEmit } = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  routeState: {
    query: {
      patient_id: 'P-1',
      institute_id: 'H-1',
      visit_id: 'V-1',
      tab: 'ward-round',
    } as Record<string, string>,
  },
  mockIdentityEmit: {
    status: 'ready' as 'ready' | 'unauthorized' | 'mismatch' | 'loading' | 'error',
    error: '',
  },
}))

vi.mock('@/services/apiService', () => ({ apiClient: { get, post } }))
vi.mock('vue-router', () => ({
  useRoute: () => reactive(routeState),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn() }),
}))
vi.mock('@/services/current-medical-record', () => ({
  loadCurrentMedicalRecord: async () => ({ success: true, data: { documents: [] } }),
}))
vi.mock('../components/DischargeRecordPanel.vue', () => ({
  default: {
    props: ['identity'],
    emits: ['identity-state', 'status-change'],
    mounted() {
      const id = this.identity as { institute_id: string; patient_id: string; visit_id: string }
      const key = `${id.institute_id}::${id.patient_id}::${id.visit_id}`
      this.$emit('identity-state', {
        caseKey: key,
        status: mockIdentityEmit.status,
        identity:
          mockIdentityEmit.status === 'ready'
            ? {
                institute_id: id.institute_id,
                patient_id: id.patient_id,
                visit_id: id.visit_id,
                name: '测试患者',
                sex: '女',
                age: '58岁',
                department: '呼吸内科',
                admission: '2026-04-01 08:00:00',
                discharge: '',
                stay_days: 3,
                mode: 'inpatient',
                hospitalization_status: 'inpatient',
                source: 'authorized_material',
              }
            : null,
        error: mockIdentityEmit.error,
      })
    },
    template: '<div data-testid="mock-discharge-panel" />',
  },
}))
vi.mock('../components/PatientPanoramaPanel.vue', () => ({ default: { template: '<div />' } }))
vi.mock('../semantic-rules/components/QCRecordCompareWorkbench.vue', () => ({ default: { template: '<div />' } }))

const props = { visitId: 'V-1', patientId: 'P-1', instituteId: 'H-1' }
const source = {
  title: '报告',
  time: '2026-04-03T07:00:00',
  document_id: 'lab-1',
  table: 'labtest_item_report',
}
const fact: RoundFact = {
  kind: '检验',
  text: '血红蛋白 98 g/L',
  previous: '112',
  delta: '-14',
  unit: 'g/L',
  sources: [source, { ...source, document_id: 'lab-0' }],
}
const baseBrief: RoundBrief = {
  mode: 'live',
  version: 'v1',
  start: '2026-04-02T09:00:00',
  end: '2026-04-03T08:00:00',
  anchor: '主治查房',
  day: 3,
  round_times: ['2026-04-02T09:00:00'],
  facts: [fact],
  tasks: [{ kind: '上次交代', text: '复查血红蛋白', state: '关联待核实', sources: [source] }],
  reminders: ['72 小时'],
  gaps: ['未取得护理记录数据'],
}
const response = (value: unknown) => ({ data: { success: true, data: value } })

function initMocks(
  actions: string[],
  critical = 0,
  extraBrief: Partial<RoundBrief> = {},
) {
  vi.resetAllMocks()
  mockIdentityEmit.status = 'ready'
  mockIdentityEmit.error = ''
  routeState.query = {
    patient_id: 'P-1',
    institute_id: 'H-1',
    visit_id: 'V-1',
    tab: 'ward-round',
  }
  const citations = actions.map((_, i) => ({
    ...source,
    index: i + 1,
    source_id: `S${i}`,
    document_id: `lab${i}`,
    label: `依据${i}`,
    snippet: `独立证据${i}`,
  }))
  const items = Array.from({ length: 5 }, (_, i) => ({
    canonical_name: `合成项目${i + 1}`,
    trend_key: `item${i}`,
    points: [],
    clinical_direction: '待核对',
    numeric_change: '1→2',
    reference_shift: '偏低(L) -> 正常',
    specimen: '全血',
    unit: 'g/L',
    is_abnormal_series: true,
    point_count: 2,
    raw_names: [`合成项目${i + 1}`],
    insert_text: '',
    source_document_ids: [`lab${i}`],
    warnings: [],
  }))
  get.mockResolvedValue(
    response({
      ...baseBrief,
      lab_trends: { items, unmerged_notes: [], total_count: 5, abnormal_count: 5 },
      status_summary: { mode: extraBrief.mode || 'live', critical_count: critical, change_count: 1, task_count: 1 },
      ...extraBrief,
    }),
  )
  post.mockImplementation(async (url: string) =>
    response(
      url.endsWith('/ai-briefing')
        ? {
            status: 'ready',
            citations,
            clinical_problems: actions.map((a, i) => ({
              title: `问题${i}`,
              status: '待核实',
              current_situation: `情况${i}`,
              bedside_check: a,
              source_ids: [`S${i}`],
              sources: [citations[i]],
              citation_indices: [i + 1],
            })),
            clinical_changes: [],
            round_focus: [],
            bedside_questions: [],
            plan_followup: [],
            unresolved_issues: [],
          }
        : { status: 'ready', questions: [] },
    ),
  )
}

describe('查房工作台 V1.5 父子交互与 Codex 独立反例永久回归', () => {
  beforeEach(() => {
    vi.resetAllMocks()
  })

  it('count only actionable checks', async () => {
    initMocks(['核对体温', ''])
    const wrap = mount(WardRoundPanel, { props })
    await flushPromises()
    const inputs = wrap.findAll('.wr-check-row input')
    expect(inputs).toHaveLength(1)
    await inputs[0].setValue(true)
    expect(wrap.get('[data-testid="wr-checked-progress"]').text()).toContain('1/1')
  })

  it('pending badge reflects uncompleted actions and syncs citation on second item check', async () => {
    initMocks(['核对体温', '核对尿量'])
    const wrap = mount(Workstation)
    await flushPromises()
    expect(wrap.get('[data-testid="docbar-ward-round-status"]').text()).toMatch(/待核(实)?\s*2/)
    const checkboxes = wrap.findAll('.wr-check-row input')
    expect(checkboxes).toHaveLength(2)
    await checkboxes[1].setValue(true)
    await flushPromises()
    expect(wrap.get('[data-testid="docbar-ward-round-status"]').text()).toMatch(/待核(实)?\s*1|1\s*项待核/)
    // 勾选第 2 项时右侧原文自动同步至第 2 项独立证据，避免仍停留第 1 项造成误认
    expect(wrap.text()).toContain('独立证据1')
    // 取消勾选恢复为待核 2
    await checkboxes[1].setValue(false)
    await flushPromises()
    expect(wrap.get('[data-testid="docbar-ward-round-status"]').text()).toMatch(/待核(实)?\s*2/)
  })

  it('open all trends', async () => {
    initMocks(['核对体温'])
    const wrap = mount(Workstation)
    await flushPromises()
    expect(wrap.text()).toContain('合成项目4')
    expect(wrap.text()).not.toContain('合成项目5')
    await wrap.findAll('button').find((x) => x.text().includes('查看全部 5 项趋势'))!.trigger('click')
    await flushPromises()
    expect(wrap.text().includes('合成项目5') || document.body.textContent?.includes('合成项目5')).toBe(true)
  })

  it('control critical badge', async () => {
    initMocks(['复查'], 1)
    const wrap = mount(Workstation)
    await flushPromises()
    expect(wrap.get('[data-testid="docbar-ward-round-status"]').text()).toContain('危急 1')
  })

  it('左栏接入权威诊断并严守历史回放截点（回放不展示未来出院诊断，出院页签未进查房不暗示已检查）', async () => {
    initMocks(['核对体温'], 0, {
      mode: 'replay',
      diagnoses: {
        admission_dx: '社区获得性肺炎\n2型糖尿病',
        discharge_dx: '',
        discharge_dx_locked: false,
        admission_dx_count: 2,
        discharge_dx_count: 0,
        discharge_dx_hidden_for_replay: true,
        mode: 'replay',
      },
    })
    const wrap = mount(Workstation)
    await flushPromises()
    expect(wrap.get('[data-testid="facts-admission-dx-list"]').text()).toContain('社区获得性肺炎')
    expect(wrap.get('[data-testid="facts-discharge-dx-empty"]').text()).toContain('历史回放不展示')
    // 查房模式隐藏出院专用“医生补充”卡片
    expect(wrap.text()).not.toContain('仅本人逐条确认的事实可免附原文依据')

    // 未切换到查房页签时，状态条显示待读取，不暗示已完成核查
    initMocks(['核对体温'])
    routeState.query.tab = 'discharge'
    const dischargeWrap = mount(Workstation)
    await flushPromises()
    expect(dischargeWrap.get('[data-testid="docbar-ward-round-status"]').text()).toBe('待读取')
    expect(get).not.toHaveBeenCalled()
  })

  it('身份未授权或冲突时禁止挂载查房面板并发起查房请求', async () => {
    initMocks(['核对体温'])
    mockIdentityEmit.status = 'unauthorized'
    mockIdentityEmit.error = '无权访问该病例'
    const wrap = mount(Workstation)
    await flushPromises()
    expect(wrap.find('[data-testid="workstation-identity-blocked"]').exists()).toBe(true)
    expect(wrap.find('[data-testid="workstation-ward-round-stage"]').exists()).toBe(false)
    expect(get).not.toHaveBeenCalled()
  })
})
