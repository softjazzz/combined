import { describe, expect, it, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import {
  clearAllCockpitSessionStorage,
  useClinicalCockpitSession,
} from '../components/ai-clinical-doc/useClinicalCockpitSession'
import WardRoundCockpitPanels from '../components/WardRoundCockpitPanels.vue'
import WardRoundTimelineCalendar from '../components/WardRoundTimelineCalendar.vue'
import type {
  ClinicalTimerItem,
  NewAbnormalAlertItem,
  PlanTrackingGroup,
} from '@/services/ward-round-service'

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
    clearAllCockpitSessionStorage()
  })

  it('stores only opaque hashes in sessionStorage without PII or clinical text', () => {
    const session = useClinicalCockpitSession()
    const caseKey = 'HOSP_01||PAT_ZHANGSAN||VIS_998877'
    expect(session.isStarred(caseKey)).toBe(false)
    session.toggleStar(caseKey)
    expect(session.isStarred(caseKey)).toBe(true)

    session.togglePlanVerified(caseKey, 'plan-item-01')
    expect(session.getVerifiedPlanIds(caseKey)).toContain('plan-item-01')

    // 核实 sessionStorage 不含任何原始三坐标、姓名或病历文本
    const dumped = Object.keys(window.sessionStorage)
      .map((k) => `${k}=${window.sessionStorage.getItem(k)}`)
      .join('\n')
    expect(dumped).not.toContain('PAT_ZHANGSAN')
    expect(dumped).not.toContain('VIS_998877')
    expect(dumped).not.toContain('HOSP_01')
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
})
