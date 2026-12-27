import { describe, expect, it, vi, beforeEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount, flushPromises } from '@vue/test-utils'
import { useAuthStore } from '@/stores/auth'
import { ApiService } from '@/services/apiService'
import { fetchPatientPanoramaSkeleton } from '@/services/patient-panorama-service'
import { loadInpatientSignals, loadRound } from '@/services/ward-round-service'
import { setClinicalSourceMode, resetClinicalSourceMode } from '@/utils/clinical-source'
import {
  clearAllCockpitSessionStorage,
  useClinicalCockpitSession,
} from '../components/ai-clinical-doc/useClinicalCockpitSession'
import AiClinicalDocInpatientOverview from '../components/ai-clinical-doc/AiClinicalDocInpatientOverview.vue'
import WardRoundAiBriefing from '../components/WardRoundAiBriefing.vue'
import WardRoundCockpitPanels from '../components/WardRoundCockpitPanels.vue'
import WardRoundPanel from '../components/WardRoundPanel.vue'
import WardRoundTimelineCalendar from '../components/WardRoundTimelineCalendar.vue'
import type {
  ClinicalTimerItem,
  NewAbnormalAlertItem,
  PlanTrackingGroup,
} from '@/services/ward-round-service'

vi.mock('@/api/clinicalSources', () => ({
  ensureClinicalSourceModeInitialized: vi.fn().mockResolvedValue(undefined),
}))

vi.mock('@/services/ward-round-service', async () => {
  const actual = await vi.importActual<typeof import('@/services/ward-round-service')>(
    '@/services/ward-round-service',
  )
  return {
    ...actual,
    loadRound: vi.fn(),
    loadFocus: vi.fn().mockResolvedValue({ status: 'empty', questions: [] }),
    loadAiBriefing: vi.fn().mockResolvedValue({ status: 'unavailable' }),
    loadInpatientSignals: vi.fn().mockResolvedValue({
      scope_title: '我的在院患者',
      data_updated_at: '2026-12-27T14:00:00',
      lookback_hours: 24,
      signal_status: 'ok',
      unavailable_sources: [],
      signals: {
        '["H1","P1","V1"]': {
          admission_days: 8,
          post_op_days: 3,
          new_report_count: 2,
          new_consultation_count: 1,
          new_critical_count: 1,
          latest_data_time: '2026-12-27T12:00:00',
        },
      },
    }),
  }
})

vi.mock('@/services/patient-panorama-service', async () => {
  const actual = await vi.importActual<typeof import('@/services/patient-panorama-service')>(
    '@/services/patient-panorama-service',
  )
  return {
    ...actual,
    fetchPatientPanoramaSkeleton: vi.fn().mockResolvedValue({
      success: true,
      data: {
        schema_version: 'patient-panorama-v1',
        case_ref: { institute_id: 'H1', patient_id: 'P1', visit_id: 'V1' },
        header: {
          department: '普外科',
          admission_date: '2026-12-20',
          discharge_date: '',
          hospitalization_days: 8,
          hospitalization_status: 'in_hospital',
          document_count: 3,
          key_event_count: 2,
          confirmed_defect_count: 0,
        },
        content_hash: 'h1',
        summary_status: 'unavailable',
        can_force_refresh: false,
        deterministic_diagnoses: [],
        qc_summary: null,
        ai_summary: null,
        days: [
          {
            day_key: '2026-12-24',
            day_index: 5,
            date: '2026-12-24',
            label: '第5天',
            is_untimed: false,
            events: [
              {
                event_id: 'e-surg',
                document_id: 'DOC-SURG',
                document_type: 'surgery_record',
                category: 'surgery',
                category_label: '手术/麻醉',
                title: '腹腔镜手术记录',
                time: '2026-12-24 14:00',
                snippet: '手术顺利完成',
                defect_count: 0,
                defect_rule_ids: [],
              },
            ],
          },
          {
            day_key: '2026-12-27',
            day_index: 8,
            date: '2026-12-27',
            label: '第8天',
            is_untimed: false,
            events: [
              {
                event_id: 'e-course',
                document_id: 'DOC-COURSE',
                document_type: 'senior_course_record',
                category: 'course',
                category_label: '病程/查房',
                title: '主任医师查房记录',
                time: '2026-12-27 09:00',
                snippet: '一般情况尚可',
                defect_count: 0,
                defect_rule_ids: [],
              },
              {
                event_id: 'e-lab',
                document_id: 'DOC-LAB',
                document_type: 'labtest_item_report',
                category: 'exam_lab',
                category_label: '检验检查',
                title: '血常规复查报告',
                time: '2026-12-27 10:30',
                snippet: 'WBC 正常',
                defect_count: 0,
                defect_rule_ids: [],
              },
            ],
          },
        ],
      },
    }),
  }
})

describe('useClinicalCockpitSession privacy and handoff isolation', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    clearAllCockpitSessionStorage()
  })

  it('stores only opaque hashes in sessionStorage for authenticated user and clears on signOut', async () => {
    const auth = useAuthStore()
    vi.spyOn(ApiService, 'login').mockResolvedValue({ success: true, data: { access_token: 'tok' } } as never)
    vi.spyOn(ApiService, 'getCurrentUser').mockResolvedValue({
      success: true,
      data: { id: 'doc-42', email: 'doc42@hospital.cn', display_name: '张医生' },
    } as never)
    await auth.signIn('doc42@hospital.cn', 'pw')

    const session = useClinicalCockpitSession()
    const caseKey = '["HOSP_01","PAT_ZHANGSAN","VIS_998877"]'
    expect(session.isStarred(caseKey)).toBe(false)
    session.toggleStar(caseKey)
    expect(session.isStarred(caseKey)).toBe(true)

    session.togglePlanVerified(caseKey, 'plan-item-01')
    expect(session.getVerifiedPlanIds(caseKey)).toContain('plan-item-01')

    // 核实 sessionStorage 仅存混淆哈希，不含任何原始三坐标、姓名或病历文本
    const keysBefore = Object.keys(window.sessionStorage).filter((k) => k.startsWith('medqc_cockpit_v1_'))
    expect(keysBefore.length).toBe(1)
    const dumped = keysBefore.map((k) => `${k}=${window.sessionStorage.getItem(k)}`).join('\n')
    expect(dumped).not.toContain('PAT_ZHANGSAN')
    expect(dumped).not.toContain('VIS_998877')
    expect(dumped).not.toContain('HOSP_01')

    // 登出后（即使页面已卸载）必须彻底清空所有驾驶舱 sessionStorage 键
    vi.spyOn(ApiService, 'logout').mockResolvedValue({ success: true } as never)
    await auth.signOut()
    const keysAfter = Object.keys(window.sessionStorage).filter((k) => k.startsWith('medqc_cockpit_v1_'))
    expect(keysAfter).toEqual([])
  })

  it('keeps unknown/anonymous sessions strictly in memory without writing sessionStorage', async () => {
    const auth = useAuthStore()
    vi.spyOn(ApiService, 'login').mockResolvedValue({ success: true, data: { access_token: 'tok' } } as never)
    vi.spyOn(ApiService, 'getCurrentUser').mockResolvedValue({ success: false } as never)
    await auth.signIn('fallback_account', 'pw')

    const session = useClinicalCockpitSession()
    session.toggleStar('["H1","P1","V1"]')
    const keys = Object.keys(window.sessionStorage).filter((k) => k.startsWith('medqc_cockpit_v1_'))
    expect(keys).toEqual([])
  })

  it('strictly clears handoff payloads when switching patient caseKey', () => {
    const session = useClinicalCockpitSession()
    session.stageMdtPoints('H1||P1||V1', ['讨论点A'])
    session.stageDischargeSupplements('H1||P1||V1', [
      { id: 's1', text: '复查血钾', category: 'pending_intent', sourceLabel: '查房' },
    ])
    session.stageWardRoundFollowups('H1||P1||V1', [
      { id: 'w1', text: 'MDT建议复查CT', sourceLabel: 'MDT' },
    ])

    session.clearCaseHandoffs('H1||P2||V2')
    expect(session.consumeMdtPoints('H1||P1||V1')).toEqual([])
    expect(session.getDischargeHandoff('H1||P1||V1')).toEqual([])
    expect(session.getWardRoundHandoff('H1||P1||V1')).toEqual([])
  })
})

describe('WardRoundCockpitPanels', () => {
  const timers: ClinicalTimerItem[] = [
    {
      key: 'admission_days',
      label: '住院天数',
      value_text: '住院第 8 天',
      days: 8,
      hours: 173,
      anchor_time: '2026-12-20T09:00:00',
      detail: '入院 2026-12-20 09:00',
      source_table: 'inpat_registration',
      source_document_id: '',
      tone: 'neutral',
    },
    {
      key: 'post_op_days',
      label: '术后天数',
      value_text: '术后第 3 天',
      days: 3,
      hours: 70,
      anchor_time: '2026-12-24T15:30:00',
      detail: '腹腔镜手术 · 2026-12-24 15:30',
      source_table: 'surgery_record',
      source_document_id: 'SURG-1',
      tone: 'info',
    },
  ]

  const planTracking: PlanTrackingGroup = {
    data_updated_at: '2026-12-27T14:00:00',
    today_followup: [
      {
        item_id: 'p-1',
        text: '复查血常规',
        action: '复查',
        target: '血常规',
        site: '',
        modality: 'definite',
        condition: '',
        target_date: '2026-12-27',
        time_of_day: 'am',
        status: 'evidence_matched',
        status_label: '已见匹配报告/执行证据',
        status_detail: '同名申请已有报告，评估情况待核实',
        origin_time: '2026-12-26T09:00:00',
        origin_title: '主任医师查房记录',
        elapsed_hours: 29,
        sources: [],
        followup_sources: [
          {
            document_id: 'DOC-LAB-1',
            title: '血常规',
            time: '2026-12-27T08:30:00',
            table: 'labtest_item_report',
            role: 'followup',
          },
        ],
      },
      {
        item_id: 'p-2',
        text: '完善胸部CT',
        action: '完善',
        target: '胸部CT',
        site: '胸部',
        modality: 'definite',
        condition: '',
        target_date: '2026-12-27',
        time_of_day: '',
        status: 'unmatched_so_far',
        status_label: '暂未找到记录',
        status_detail: '未见对应医嘱或报告记录',
        origin_time: '2026-12-26T09:00:00',
        origin_title: '主任医师查房记录',
        elapsed_hours: 29,
        sources: [],
        followup_sources: [],
      },
    ],
    tomorrow_plan: [
      {
        item_id: 'p-3',
        text: '明日复查电解质',
        action: '复查',
        target: '电解质',
        site: '',
        modality: 'definite',
        condition: '',
        target_date: '2026-12-28',
        time_of_day: 'am',
        status: 'unmatched_so_far',
        status_label: '暂未找到记录',
        status_detail: '计划日未到',
        origin_time: '2026-12-27T09:00:00',
        origin_title: '日常病程记录',
        elapsed_hours: 5,
        sources: [],
        followup_sources: [],
      },
    ],
  }

  const alerts: NewAbnormalAlertItem[] = [
    {
      alert_id: 'a-1',
      category: 'critical_value',
      category_label: '危急值/抢救',
      title: '血钾 2.7 mmol/L',
      summary: '血钾 2.7 mmol/L（PL）',
      event_time: '2026-12-27T08:00:00',
      elapsed_hours: 6,
      data_updated_at: '2026-12-27T14:00:00',
      sources: [
        {
          document_id: 'DOC-CV-1',
          title: '危急值记录',
          time: '2026-12-27T08:00:00',
          table: 'crisis_value_record',
        },
      ],
    },
  ]

  it('renders timers, 4-state tracking, tomorrow split, alerts tab and handoff emits', async () => {
    const wrapper = mount(WardRoundCockpitPanels, {
      props: {
        timers,
        planTracking,
        alerts,
        dataUpdatedAt: '2026-12-27T14:00:00',
        verifiedPlanIds: ['p-1'],
        allowVerify: true,
        enableHandoff: true,
      },
    })

    expect(wrapper.find('[data-testid="wr-timer-admission_days"]').text()).toContain('住院第 8 天')
    expect(wrapper.find('[data-testid="wr-timer-post_op_days"]').text()).toContain('术后第 3 天')
    expect(wrapper.find('[data-testid="wr-plan-item-p-1"]').text()).toContain('医生已核实')
    expect(wrapper.find('[data-testid="wr-plan-item-p-2"]').text()).toContain('暂未找到记录')
    expect(wrapper.find('[data-testid="wr-plan-tomorrow-p-3"]').text()).toContain('明日复查电解质')
    expect(wrapper.text()).toContain('不替代 HIS/EMR 医嘱执行')

    await wrapper.find('[data-testid="wr-verify-plan-p-2"]').trigger('click')
    expect(wrapper.emitted('toggle-verify')?.[0]).toEqual(['p-2'])

    await wrapper.find('[data-testid="wr-handoff-to-mdt"]').trigger('click')
    const mdtPayload = wrapper.emitted('send-to-mdt')?.[0]?.[0] as string[] | undefined
    expect(mdtPayload?.length ?? 0).toBeGreaterThan(0)

    await wrapper.find('[data-testid="wr-handoff-to-discharge"]').trigger('click')
    const dischPayload = wrapper.emitted('send-to-discharge')?.[0]?.[0] as unknown[] | undefined
    expect(dischPayload?.length ?? 0).toBeGreaterThan(0)

    await wrapper.find('[data-testid="wr-cockpit-tab-alerts"]').trigger('click')
    expect(wrapper.find('[data-testid="wr-alert-item-critical_value"]').text()).toContain('血钾 2.7 mmol/L')
  })
})

describe('WardRoundTimelineCalendar', () => {
  it('renders 7-day calendar strip and category-filtered timeline', async () => {
    const wrapper = mount(WardRoundTimelineCalendar, {
      props: {
        visitId: 'V1',
        instituteId: 'H1',
        patientId: 'P1',
        mode: 'calendar',
      },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="wr-7day-calendar"]').exists()).toBe(true)
    expect(wrapper.findAll('.wrtc-cal-day')).toHaveLength(7)
    expect(wrapper.text()).toContain('主任医师查房记录')

    await wrapper.find('[data-testid="wr-cal-day-2026-12-24"]').trigger('click')
    expect(wrapper.text()).toContain('腹腔镜手术记录')

    await wrapper.setProps({ mode: 'timeline' })
    const pills = wrapper.findAll('.wrtc-filter-pill')
    const surgeryPill = pills.find((p) => p.text() === '手术')
    expect(surgeryPill).toBeTruthy()
    await surgeryPill!.trigger('click')
    expect(wrapper.text()).toContain('腹腔镜手术记录')
    expect(wrapper.text()).not.toContain('血常规复查报告')
  })

  it('prevents stale patient A response from overwriting patient B during rapid bed switch', async () => {
    let resolvePatientA!: (value: unknown) => void
    const mockFetch = vi.mocked(fetchPatientPanoramaSkeleton)
    mockFetch.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePatientA = resolve
        }) as never,
    )
    mockFetch.mockResolvedValueOnce({
      success: true,
      data: {
        schema_version: 'patient-panorama-v1',
        case_ref: { institute_id: 'H1', patient_id: 'P2', visit_id: 'V2' },
        header: {
          department: '呼吸科',
          admission_date: '2026-12-22',
          discharge_date: '',
          hospitalization_days: 6,
          hospitalization_status: 'in_hospital',
          document_count: 1,
          key_event_count: 1,
          confirmed_defect_count: 0,
        },
        content_hash: 'h2',
        summary_status: 'unavailable',
        can_force_refresh: false,
        deterministic_diagnoses: [],
        qc_summary: null,
        ai_summary: null,
        days: [
          {
            day_key: '2026-12-27',
            day_index: 6,
            date: '2026-12-27',
            label: '第6天',
            is_untimed: false,
            events: [
              {
                event_id: 'e-b',
                document_id: 'DOC-B',
                document_type: 'daily_course_record',
                category: 'course',
                category_label: '病程/查房',
                title: '患者B专属病程记录',
                time: '2026-12-27 09:30',
                snippet: '患者B病情稳定',
                defect_count: 0,
                defect_rule_ids: [],
              },
            ],
          },
        ],
      },
    } as never)

    const wrapper = mount(WardRoundTimelineCalendar, {
      props: { visitId: 'V1', instituteId: 'H1', patientId: 'P1', mode: 'timeline' },
    })
    // 在患者A请求尚未返回时快速切换到患者B
    await wrapper.setProps({ visitId: 'V2', instituteId: 'H1', patientId: 'P2' })
    await flushPromises()
    expect(wrapper.text()).toContain('患者B专属病程记录')

    // 患者A的迟到响应到达，严禁覆盖患者B界面
    resolvePatientA({
      success: true,
      data: {
        schema_version: 'patient-panorama-v1',
        case_ref: { institute_id: 'H1', patient_id: 'P1', visit_id: 'V1' },
        days: [
          {
            day_key: '2026-12-27',
            day_index: 8,
            date: '2026-12-27',
            label: '第8天',
            is_untimed: false,
            events: [
              {
                event_id: 'e-a',
                document_id: 'DOC-A',
                document_type: 'daily_course_record',
                category: 'course',
                category_label: '病程/查房',
                title: '患者A迟到污染记录',
                time: '2026-12-27 08:00',
                snippet: '',
                defect_count: 0,
                defect_rule_ids: [],
              },
            ],
          },
        ],
      },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('患者B专属病程记录')
    expect(wrapper.text()).not.toContain('患者A迟到污染记录')
  })
})

describe('AiClinicalDocInpatientOverview contract & replay isolation', () => {
  it('matches JSON caseKey from backend signals and shows total truncation count', async () => {
    vi.spyOn(ApiService, 'getRaw').mockResolvedValue({
      data: {
        data: {
          total: 35,
          records: [
            {
              institute_id: 'H1',
              patient_id: 'P1',
              visit_id: 'V1',
              patient_name: '张三',
              department: '普外科',
              admission_date: '2026-12-20',
            },
          ],
        },
      },
    } as never)

    const wrapper = mount(AiClinicalDocInpatientOverview, {
      props: { isStarred: () => false, ready: true },
    })
    await flushPromises()

    expect(loadInpatientSignals).toHaveBeenCalled()
    expect(wrapper.text()).toContain('我的在院患者')
    expect(wrapper.text()).toContain('共 35 人 · 本页前 1 人')
    expect(wrapper.text()).toContain('术后第 3 天')
    expect(wrapper.text()).toContain('新危急值 1')
    wrapper.unmount()
  })

  it('hides live timeline/calendar tabs in readonly replay mode of WardRoundAiBriefing', () => {
    const wrapper = mount(WardRoundAiBriefing, {
      props: {
        loading: false,
        readonly: true,
        visitId: 'V1',
        instituteId: 'H1',
        patientId: 'P1',
        briefing: {
          status: 'ready',
          model: 'test',
          generated_at: '2026-12-27T10:00:00',
          cached: false,
          mode: 'auto',
          thinking_enabled: false,
          one_line_summary: '摘要',
          round_focus: [],
          bedside_questions: [],
          source_catalog: [],
        } as never,
      },
    })
    expect(wrapper.find('[data-testid="wr-right-tab-timeline"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="wr-right-tab-calendar"]').exists()).toBe(false)
  })

  it('shows 暂不可用 instead of fake 0 on signal query failure and clears stale alerts when switching clinical source', async () => {
    resetClinicalSourceMode()
    vi.spyOn(ApiService, 'getRaw').mockResolvedValue({
      data: {
        data: {
          total: 1,
          records: [
            {
              institute_id: 'H1',
              patient_id: 'P1',
              visit_id: 'V1',
              patient_name: '张三',
              department: '普外科',
              admission_date: '2026-12-20',
            },
          ],
        },
      },
    } as never)

    const mockSignals = vi.mocked(loadInpatientSignals)
    // 1. 来源 A 成功加载，展示「术后第 3 天」「新危急值 1」
    mockSignals.mockResolvedValueOnce({
      scope_title: '我的在院患者',
      data_updated_at: '2026-12-27T14:00:00',
      lookback_hours: 24,
      signal_status: 'ok',
      unavailable_sources: [],
      signals: {
        '["H1","P1","V1"]': {
          admission_days: 8,
          post_op_days: 3,
          new_report_count: 2,
          new_consultation_count: 1,
          new_critical_count: 1,
          latest_data_time: '2026-12-27T12:00:00',
        },
      },
    })
    const wrapper = mount(AiClinicalDocInpatientOverview, {
      props: { isStarred: () => false, ready: true },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('新危急值 1')
    expect(wrapper.text()).toContain('术后第 3 天')

    // 2. 切换临床数据源后，新来源信号接口失败 -> 必须立即清空旧来源提醒并显示「暂不可用」，绝不残留旧提醒或显示 0 例
    mockSignals.mockRejectedValueOnce(new Error('timeout'))
    setClinicalSourceMode('legacy_compat', 'legacy_pg')
    await flushPromises()
    expect(wrapper.find('[data-testid="ai-doc-signal-status-unavailable"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="ai-doc-kpi-unavailable"]').text()).toContain('暂不可用')
    expect(wrapper.text()).not.toContain('新危急值 1')
    expect(wrapper.text()).not.toContain('术后第 3 天')
    expect(wrapper.text()).not.toContain('近24h新报告 0 例')

    // 3. 部分来源不可用 -> 明确提示「数据不完整」与「近24h危急值 暂不可用」
    mockSignals.mockResolvedValueOnce({
      scope_title: '我的在院患者',
      data_updated_at: '2026-12-27T14:05:00',
      lookback_hours: 24,
      signal_status: 'partial',
      unavailable_sources: ['危急值记录', '手术记录', '麻醉记录', '检验报告'],
      metric_availability: {
        admission: false,
        post_op: false,
        new_report: false,
        new_consultation: true,
        new_critical: false,
      },
      signals: {
        '["H1","P1","V1"]': {
          admission_days: null,
          post_op_days: null,
          new_report_count: null,
          new_consultation_count: 1,
          new_critical_count: null,
          latest_data_time: '2026-12-27T10:00:00',
        },
      },
    })
    await wrapper.find('[data-testid="ai-doc-overview-refresh"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="ai-doc-signal-status-partial"]').text()).toContain('数据不完整')
    // Codex R3 反例：仅会诊表正常，其余表缺失 -> 会诊正常计数 1 例，报告/危急值/术后均显示暂不可用（绝非 0）
    expect(wrapper.find('[data-testid="ai-doc-kpi-consults"]').text()).toContain('1 例')
    expect(wrapper.find('[data-testid="ai-doc-kpi-reports"]').text()).toContain('暂不可用')
    expect(wrapper.find('[data-testid="ai-doc-kpi-criticals"]').text()).toContain('暂不可用')
    expect(wrapper.find('[data-testid="ai-doc-kpi-postop"]').text()).toContain('暂不可用')
    expect(wrapper.find('[data-testid="ai-doc-kpi-reports"]').text()).not.toContain('0 例')
    expect(wrapper.find('[data-testid="ai-doc-kpi-postop"]').text()).not.toContain('0 人')

    // 4. 正常查询确实为 0 的对照：全部指标可用且真实为 0 -> 显示 0 例 / 0 人，不误报暂不可用
    mockSignals.mockResolvedValueOnce({
      scope_title: '我的在院患者',
      data_updated_at: '2026-12-27T14:10:00',
      lookback_hours: 24,
      signal_status: 'ok',
      unavailable_sources: [],
      metric_availability: {
        admission: true,
        post_op: true,
        new_report: true,
        new_consultation: true,
        new_critical: true,
      },
      signals: {
        '["H1","P1","V1"]': {
          admission_days: 8,
          post_op_days: null,
          new_report_count: 0,
          new_consultation_count: 0,
          new_critical_count: 0,
          latest_data_time: null,
        },
      },
    })
    await wrapper.find('[data-testid="ai-doc-overview-refresh"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="ai-doc-signal-status-partial"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="ai-doc-kpi-reports"]').text()).toContain('0 例')
    expect(wrapper.find('[data-testid="ai-doc-kpi-consults"]').text()).toContain('0 例')
    expect(wrapper.find('[data-testid="ai-doc-kpi-criticals"]').text()).toContain('0 例')
    expect(wrapper.find('[data-testid="ai-doc-kpi-postop"]').text()).toContain('0 人')
    wrapper.unmount()
  })

  it('disables cross-document handoff and MDT relay banner during historical replay in WardRoundPanel', async () => {
    vi.mocked(loadRound).mockResolvedValueOnce({
      mode: 'replay',
      version: 'v-replay-1',
      start: '2026-12-19T09:00:00',
      end: '2026-12-20T09:00:00',
      day: 2,
      anchor: '2026-12-19T09:00:00',
      round_times: ['2026-12-20T09:00:00'],
      facts: [],
      tasks: [],
      reminders: [],
      gaps: [],
      clinical_timers: [],
      plan_tracking: {
        data_updated_at: '2026-12-20T09:00:00',
        today_followup: [
          {
            item_id: 'hist-plan-1',
            text: '12月20日历史计划：明日复查CT',
            action: '复查',
            target: 'CT',
            site: '',
            modality: 'definite',
            condition: '',
            target_date: '2026-12-21',
            time_of_day: '',
            status: 'unmatched_so_far',
            status_label: '暂未找到记录',
            status_detail: '历史时点未见记录',
            origin_time: '2026-12-20T08:00:00',
            origin_title: '查房记录',
            elapsed_hours: 1,
            sources: [],
            followup_sources: [],
          },
        ],
        tomorrow_plan: [],
      },
      new_abnormal_alerts: [
        {
          alert_id: 'hist-alert-1',
          category: 'critical_value',
          category_label: '危急值/抢救',
          title: '历史血钾异常',
          summary: '血钾 2.8 mmol/L',
          event_time: '2026-12-20T07:00:00',
          elapsed_hours: 2,
          data_updated_at: '2026-12-20T09:00:00',
          sources: [],
        },
      ],
      data_updated_at: '2026-12-20T09:00:00',
    })

    const wrapper = mount(WardRoundPanel, {
      props: {
        visitId: 'V1',
        instituteId: 'H1',
        patientId: 'P1',
        allowVerify: true,
        enableHandoff: true,
        mdtFollowupItems: [{ id: 'm1', text: '当前MDT意见', sourceLabel: 'MDT' }],
      },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="wr-cockpit-board"]').exists()).toBe(true)
    // 历史回放模式下，严禁出现带入 MDT / 带入出院随访按钮及医生核实按钮、当前 MDT 跟进条
    expect(wrapper.find('[data-testid="wr-handoff-to-mdt"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="wr-handoff-to-discharge"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="wr-verify-plan-hist-plan-1"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="wr-mdt-relay-banner"]').exists()).toBe(false)
  })
})
