import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { apiGet, apiPost } = vi.hoisted(() => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
}))

vi.mock('@/services/apiService', () => ({
  apiClient: {
    get: (...args: unknown[]) => apiGet(...args),
    post: (...args: unknown[]) => apiPost(...args),
  },
}))

import {
  buildPlainTextRoleReport,
  canViewPatientPanorama,
  formatPanoramaTimestamp,
  type PanoramaAiSummary,
  type PanoramaSkeletonData,
} from '@/services/patient-panorama-service'
import PatientPanoramaPanel from '../PatientPanoramaPanel.vue'

function makeAiSummary(): PanoramaAiSummary {
  return {
    one_line_summary: '合成测试病例：抗感染 48 小时无效后升级方案并明确病原，第 7 天体温正常，第 12 天出院。',
    diagnosis_evolution: [
      {
        stage_label: '入院拟诊',
        diagnosis: '肺部感染待查',
        status: 'suspected',
        reasoning: '发热咳黄痰，胸部CT右下肺渗出',
        date: '2026-06-01',
        source_doc_ids: ['doc-adm-1'],
      },
      {
        stage_label: '出院确诊',
        diagnosis: '社区获得性肺炎',
        status: 'confirmed',
        reasoning: '培养阳性，升级治疗后反应良好',
        date: '2026-06-12',
        source_doc_ids: ['doc-dis-12'],
      },
    ],
    day_highlights: [
      {
        day_key: 'day-1',
        headline: '入院拟诊肺部感染，启动经验性抗感染',
        key_changes: ['胸部 CT 右下肺渗出', '予头孢哌酮舒巴坦静滴'],
        source_doc_ids: ['doc-adm-1', 'doc-first-1'],
      },
      {
        day_key: 'day-12',
        headline: '复查渗出吸收，口服序贯出院',
        key_changes: ['体温正常 5 天'],
        source_doc_ids: ['doc-dis-12'],
      },
    ],
    role_views: {
      handover: {
        title: '交接班 1 分钟速览',
        current_status: '已出院，体温正常 5 天，复查渗出明显吸收。',
        watch_points: [{ text: '右侧少量胸腔积液未复查', source_doc_ids: ['doc-adm-1'] }],
        pending_actions: [{ text: '出院 2 周后门诊复查胸部 CT', source_doc_ids: ['doc-dis-12'] }],
      },
      chief_round: {
        title: '主任查房摘要',
        course_trajectory: '第 3 天升级抗感染，第 7 天体温正常。',
        treatment_response: '升级治疗后炎症指标持续下降。',
        risk_alerts: [{ text: '注意随访肝肾功能', source_doc_ids: ['doc-dis-12'] }],
      },
      mdt: {
        title: 'MDT 会诊汇报稿',
        case_brief: '重症肺炎经经验性方案升级后好转。',
        key_dilemmas: [{ text: '初始方案覆盖不足', source_doc_ids: ['doc-first-1'] }],
        discussion_points: [{ text: '门诊序贯疗程确认', source_doc_ids: ['doc-dis-12'] }],
      },
    },
  }
}

function makeSkeleton(overrides: Partial<PanoramaSkeletonData> = {}): PanoramaSkeletonData {
  return {
    schema_version: 'patient-panorama-v1',
    case_ref: { institute_id: 'SYN-INST', patient_id: 'SYN-PAT-01', visit_id: 'SYN-VIS-01' },
    header: {
      department: '呼吸内科',
      admission_date: '2026-06-01',
      discharge_date: '2026-06-12',
      hospitalization_days: 12,
      hospitalization_status: 'discharged',
      document_count: 4,
      key_event_count: 3,
      confirmed_defect_count: 2,
    },
    content_hash: 'abc123',
    summary_status: 'cached',
    generated_at: '2026-12-09T20:40:00+08:00',
    can_force_refresh: true,
    days: [
      {
        day_key: 'day-1',
        day_index: 1,
        date: '2026-06-01',
        label: '第 1 天（2026-06-01）',
        is_untimed: false,
        events: [
          {
            event_id: 'evt-1',
            document_id: 'doc-adm-1',
            document_type: 'admission_record',
            category: 'admission',
            category_label: '入院',
            title: '入院记录',
            time: '2026-06-01 09:00',
            snippet: '合成主诉预览',
            defect_count: 0,
            defect_rule_ids: [],
          },
          {
            event_id: 'evt-2',
            document_id: 'doc-first-1',
            document_type: 'first_course_record',
            category: 'course',
            category_label: '病程',
            title: '首次病程记录',
            time: '2026-06-01 11:00',
            snippet: '合成首程预览',
            defect_count: 1,
            defect_rule_ids: ['LX0609-02-01-03'],
          },
        ],
      },
      {
        day_key: 'day-5',
        day_index: 5,
        date: '2026-06-05',
        label: '第 5 天（2026-06-05）',
        is_untimed: false,
        events: [
          {
            event_id: 'evt-5',
            document_id: 'doc-consult-5',
            document_type: 'consultation_record',
            category: 'consultation',
            category_label: '会诊',
            title: '感染科会诊记录',
            time: '2026-06-05 14:00',
            snippet: '合成会诊预览',
            defect_count: 1,
            defect_rule_ids: ['LX0609-04-02-01'],
          },
        ],
      },
      {
        day_key: 'day-12',
        day_index: 12,
        date: '2026-06-12',
        label: '第 12 天（2026-06-12）',
        is_untimed: false,
        events: [
          {
            event_id: 'evt-12',
            document_id: 'doc-dis-12',
            document_type: 'discharge_record',
            category: 'discharge',
            category_label: '出院',
            title: '出院记录',
            time: '2026-06-12 09:30',
            snippet: '合成出院预览',
            defect_count: 0,
            defect_rule_ids: [],
          },
        ],
      },
    ],
    deterministic_diagnoses: [
      {
        stage: 'admission',
        label: '入院诊断',
        diagnosis: '社区获得性肺炎',
        date: '2026-06-01',
        source_doc_ids: ['doc-adm-1'],
      },
    ],
    qc_summary: {
      available: true,
      confirmed_defect_count: 2,
      defects: [
        {
          rule_id: 'LX0609-04-02-01',
          rule_name: '会诊记录：会诊意见未在病程中落实',
          finding: '会诊建议未见次日病程回应',
          source_doc_ids: ['doc-consult-5'],
        },
        {
          rule_id: 'LX0609-05-03-02',
          rule_name: '操作前小结缺失',
          finding: '检查前未见术前小结，无对应文书可定位',
          source_doc_ids: [],
        },
      ],
    },
    ai_summary: makeAiSummary(),
    ...overrides,
  }
}

describe('patient-panorama-service helpers', () => {
  it('enforces read role whitelist matching backend emr_render rules', () => {
    expect(canViewPatientPanorama(['admin'])).toBe(true)
    expect(canViewPatientPanorama(['doctor'])).toBe(true)
    expect(canViewPatientPanorama(['dept_qc'])).toBe(true)
    expect(canViewPatientPanorama(['qc_staff'])).toBe(false)
    expect(canViewPatientPanorama(['coder', 'reviewer'])).toBe(false)
    expect(canViewPatientPanorama([])).toBe(false)
  })

  it('formats ISO timestamp and builds zero-PHI plain-text role reports', () => {
    expect(formatPanoramaTimestamp('2026-12-09T20:40:00+08:00')).toBe('12-09 20:40')
    const text = buildPlainTextRoleReport('handover', makeAiSummary().role_views)
    expect(text).toContain('交接班 1 分钟速览')
    expect(text).toContain('已出院，体温正常 5 天')
    expect(text).toContain('AI 辅助提炼，仅供参考')
    expect(text).not.toContain('SYN-PAT')
    expect(text).not.toContain('SYN-VIS')
  })
})

describe('PatientPanoramaPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('准备 MDT 无需先调用摘要，切换病例关闭旧弹窗并重新核验权限', async () => {
    const pending = makeSkeleton({ summary_status: 'pending', ai_summary: null, can_prepare_mdt: true })
    apiGet.mockResolvedValueOnce({ status: 200, data: { success: true, data: pending } })
    const wrapper = mount(PatientPanoramaPanel, {
      props: { visitId: 'SYN-VIS-01', instituteId: 'SYN-INST', patientId: 'SYN-PAT-01' },
      global: {
        stubs: {
          MdtSetupModal: {
            props: ['caseRef', 'open'],
            template: '<div v-if="open" data-testid="mdt-open">{{ caseRef.visit_id }}</div>',
          },
        },
      },
    })
    await flushPromises()
    await wrapper.get('[data-testid="mdt-prepare"]').trigger('click')
    expect(wrapper.get('[data-testid="mdt-open"]').text()).toBe('SYN-VIS-01')
    apiGet.mockResolvedValueOnce({ status: 200, data: { success: true, data: makeSkeleton() } })
    await wrapper.setProps({ visitId: 'SYN-VIS-02' })
    await flushPromises()
    expect(wrapper.find('[data-testid="mdt-open"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="mdt-prepare"]').exists()).toBe(false)
    expect(apiPost).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('renders cached panorama with timestamp, force refresh button, QC linkage, and open-document emit', async () => {
    apiGet.mockResolvedValueOnce({ status: 200, data: { success: true, data: makeSkeleton() } })

    const wrapper = mount(PatientPanoramaPanel, {
      props: { visitId: 'SYN-VIS-01', instituteId: 'SYN-INST', patientId: 'SYN-PAT-01' },
    })
    await flushPromises()

    expect(apiPost).not.toHaveBeenCalled()
    expect(wrapper.get('[data-testid="panorama-status-pill"]').text()).toContain('已生成 · 12-09 20:40')
    expect(wrapper.find('[data-testid="panorama-force-refresh-btn"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="panorama-one-line-summary"]').text()).toContain('合成测试病例')
    // 生成后：汇报稿紧跟主卡，分区导航带各区计数
    expect(wrapper.find('[data-testid="panorama-role-card"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="panorama-anchor-role"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="panorama-anchor-qc"]').text()).toContain('质控断链')
    // 断链按规则名前缀分组，首条默认展开
    expect(wrapper.get('[data-testid="panorama-qc-card"]').text()).toContain('会诊记录')
    expect(wrapper.get('[data-testid="qc-defect-card-LX0609-04-02-01"]').classes()).toContain('is-open')

    // Missing-record defect has no locate button; anchored defect has locate button and expands all-days when clicked
    expect(wrapper.find('[data-testid="locate-defect-LX0609-05-03-02"]').exists()).toBe(false)
    await wrapper.get('[data-testid="qc-defect-card-LX0609-04-02-01"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="panorama-all-days-index"]').exists()).toBe(true)

    await wrapper.get('[data-testid="locate-defect-LX0609-04-02-01"]').trigger('click')
    const emitted = wrapper.emitted('open-document')
    expect(emitted).toBeTruthy()
    expect(emitted?.[0]?.[0]).toEqual({
      documentId: 'doc-consult-5',
      documentType: 'consultation_record',
    })

    // Switching role tab works without any extra API call
    await wrapper.get('[data-testid="role-tab-chief_round"]').trigger('click')
    expect(wrapper.get('[data-testid="panorama-role-columns"]').text()).toContain('病情走向')
    expect(wrapper.get('[data-testid="panorama-role-columns"]').text()).toContain('治疗反应')
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('hides force refresh for non-manager and never disguises null qc_summary as zero defects', async () => {
    apiGet.mockResolvedValueOnce({
      status: 200,
      data: {
        success: true,
        data: makeSkeleton({
          can_force_refresh: false,
          qc_summary: null,
          header: {
            ...makeSkeleton().header,
            confirmed_defect_count: null,
          },
        }),
      },
    })

    const wrapper = mount(PatientPanoramaPanel, {
      props: { visitId: 'SYN-VIS-01', instituteId: 'SYN-INST', patientId: 'SYN-PAT-01' },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="panorama-force-refresh-btn"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="panorama-metric-defects"]').text()).toContain('—')
    expect(wrapper.get('[data-testid="panorama-qc-unavailable"]').text()).toContain(
      '不代表本病例没有问题',
    )
  })

  it('does not auto-call summary on pending skeleton; triggers only when user clicks generate button, and handles failed retry', async () => {
    apiGet.mockResolvedValueOnce({
      status: 200,
      data: {
        success: true,
        data: makeSkeleton({
          summary_status: 'pending',
          ai_summary: null,
          generated_at: null,
          can_force_refresh: false,
        }),
      },
    })

    const wrapper = mount(PatientPanoramaPanel, {
      props: { visitId: 'SYN-VIS-01', instituteId: 'SYN-INST', patientId: 'SYN-PAT-01' },
    })
    await flushPromises()

    // Skeleton loaded with 0 LLM calls: manual trigger button is shown and QC defects are already usable
    expect(apiPost).not.toHaveBeenCalled()
    expect(wrapper.find('[data-testid="panorama-generate-btn"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="panorama-status-pill"]').text()).toContain('AI 速读未生成')
    // 未生成时不渲染汇报卡，只留占位条；导航也不出现「汇报稿」
    expect(wrapper.find('[data-testid="panorama-role-card"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="panorama-role-pending"]').text()).toContain('生成 AI 速读后可用')
    expect(wrapper.get('[data-testid="panorama-role-pending"]').text()).toContain('MDT 会诊')
    expect(wrapper.find('[data-testid="panorama-anchor-role"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="locate-defect-LX0609-04-02-01"]').exists()).toBe(true)

    // User clicks "生成 AI 速读" -> returns failed degraded state
    apiPost.mockResolvedValueOnce({
      status: 200,
      data: {
        success: true,
        data: {
          schema_version: 'patient-panorama-v1',
          content_hash: 'abc123',
          summary_status: 'failed',
          generated_at: null,
          cache_hit: false,
          notice: 'AI 辅助提炼，仅供参考，请以原始病历为准',
          error_message: 'AI 提炼暂时不可用，请稍后重试',
          ai_summary: null,
        },
      },
    })
    await wrapper.get('[data-testid="panorama-generate-btn"]').trigger('click')
    await flushPromises()

    expect(apiPost).toHaveBeenCalledTimes(1)
    expect(apiPost).toHaveBeenLastCalledWith(
      '/api/v1/patient-panorama/SYN-VIS-01/summary',
      expect.objectContaining({ force_refresh: false }),
      expect.any(Object),
    )
    expect(wrapper.get('[data-testid="panorama-degraded-bar"]').text()).toContain('AI 提炼暂时不可用')
    expect(wrapper.get('[data-testid="panorama-role-unavailable"]').text()).toContain('当前不可用')
    expect(wrapper.get('[data-testid="panorama-copy-role-btn"]').attributes('disabled')).toBeDefined()

    // Clicking retry sends force_refresh: false even when can_force_refresh is false
    apiPost.mockResolvedValueOnce({
      status: 200,
      data: {
        success: true,
        data: {
          schema_version: 'patient-panorama-v1',
          content_hash: 'abc123',
          summary_status: 'ready',
          generated_at: '2026-12-09T20:55:00+08:00',
          cache_hit: false,
          notice: 'AI 辅助提炼，仅供参考，请以原始病历为准',
          error_message: null,
          ai_summary: makeAiSummary(),
        },
      },
    })
    await wrapper.get('[data-testid="panorama-retry-summary-btn"]').trigger('click')
    await flushPromises()

    expect(apiPost).toHaveBeenCalledTimes(2)
    expect(apiPost).toHaveBeenLastCalledWith(
      '/api/v1/patient-panorama/SYN-VIS-01/summary',
      expect.objectContaining({ force_refresh: false }),
      expect.any(Object),
    )
    expect(wrapper.get('[data-testid="panorama-one-line-summary"]').text()).toContain('合成测试病例')
  })
})
