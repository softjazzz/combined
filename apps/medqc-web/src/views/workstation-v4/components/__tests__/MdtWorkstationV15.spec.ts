import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import WorkstationDocBar from '../discharge-workstation/WorkstationDocBar.vue'
import MdtWorkstationTab from '../mdt-workstation/MdtWorkstationTab.vue'
import MdtMaterialView from '../../MdtMaterialView.vue'
import {
  exportMdt,
  getMdtDraft,
  listMdtVersions,
  MdtPrepareError,
  prepareMdt,
  submitMdt,
  type MdtDraft,
  type PreparedCase,
} from '@/services/mdt-material-service'
import { fetchLabTrends } from '@/services/discharge-records'

vi.mock('@/services/mdt-material-service', async (actual) => {
  const real = await actual<typeof import('@/services/mdt-material-service')>()
  return {
    ...real,
    prepareMdt: vi.fn(),
    listMdtVersions: vi.fn(),
    getMdtDraft: vi.fn(),
    submitMdt: vi.fn(),
    exportMdt: vi.fn(),
  }
})

vi.mock('@/services/discharge-records', async (actual) => {
  const real = await actual<typeof import('@/services/discharge-records')>()
  return {
    ...real,
    fetchLabTrends: vi.fn(),
  }
})

const identity = { institute_id: 'SYN-I01', patient_id: 'SYN-P01', visit_id: 'SYN-V01' }

function samplePrepared(): PreparedCase {
  return {
    generation_enabled: true,
    source_token: 'tok-v15',
    admission_time: '2026-08-06T08:00:00+08:00',
    discharge_time: '2026-08-20T10:00:00+08:00',
    department: '胸外科',
    default_mode: 'replay',
    default_anchor_record_id: 'C1',
    anchors: [
      {
        anchor_type: 'consultation',
        anchor_record_id: 'C1',
        record_time: '2026-08-19T20:00:00+08:00',
        department: '呼吸内科',
        is_mdt: false,
      },
    ],
    selected: {
      mode: 'replay',
      cutoff_time: '2026-08-19T20:00:00+08:00',
      anchor: { anchor_type: 'consultation', anchor_record_id: 'C1' },
    },
    source_content_hash: 'h'.repeat(64),
    availability: { lab: 'available', exam: 'available', drug_order: 'missing' },
    source_coverage: [
      { source_key: 'admission_record', label: '入院记录/首次病程', status: 'available', status_label: '已获取', count: 2 },
      { source_key: 'pathology_reports', label: '病理报告', status: 'not_integrated', status_label: '暂未接入', count: 0 },
      { source_key: 'drug_orders', label: '在用长期医嘱', status: 'not_integrated', status_label: '暂未接入', count: 0 },
    ],
    estimated_counts: {
      intensive_docs: 3,
      light_docs: 2,
      lab_items: 4,
      lab_rows: 12,
      exam_reports: 2,
      gaps: 1,
    },
    consultation_requests: [{ record_id: 'CR1', request_time: '2026-08-19T12:00:00+08:00', purpose: '评估术后抗凝时机' }],
    prefill_reason: '',
    default_departments: ['呼吸内科'],
    clues: [],
    gaps: { qc: [], department_checklist: [] },
    warnings: [],
  }
}

function signedDraft(): MdtDraft {
  return {
    material_id: 'M-V15-1',
    version: 1,
    revision: 4,
    status: 'reviewed',
    mode: 'replay',
    scene: 'internal',
    length: 'standard',
    cutoff_time: '2026-08-19T20:00:00+08:00',
    anchor: { anchor_type: 'consultation', anchor_record_id: 'C1' },
    review_enabled: true,
    pending_director: false,
    first_signed_at: null,
    reviewed_at: '2026-08-19T21:00:00+08:00',
    source_outdated: false,
    permissions: {
      can_edit: false,
      can_review: false,
      can_evidence: true,
      can_archive: true,
      can_compare: false,
      can_regenerate: true,
      can_export: true,
    },
    blockers: [],
    block_actions: {},
    stats_json: { total_blocks: 2, intensive_docs: 2, light_docs: 1, reference_count: 2 },
    content_json: {
      schema_version: 'mdt-v3',
      patient_info: { department: '胸外科', sex: '女', age: '72岁', hospital_days: 14 },
      title: { block_id: 'b-title-1', text: '右肺上叶切除术后评估', inferred: false, fact_ids: [] },
      discussion_points: [{ text: '术后抗凝时机？', origin: 'doctor' }],
      departments: ['呼吸内科'],
      summary: [{ block_id: 'b-s-1', text: '患者右肺上叶切除术后恢复中。', inferred: true, fact_ids: ['F1'] }],
      course: [{ block_id: 'b-c-1', text: '08-18 超声示小腿肌间静脉血栓。', inferred: false, fact_ids: ['F2'] }],
      raw_diagnoses: [{ diagnosis_name: '右肺结节', diagnosis_type: '入院诊断', diagnosis_source: '入院记录' }],
      diagnoses: [],
      key_findings: [],
      treatment: [],
      prior_consults: [],
      raw_consultations: [],
      surgeries: [],
      labs: [],
      exams: [],
      orders: [],
      stopped_orders: [],
      issues: [
        {
          point_index: 1,
          conflict: { block_id: 'b-is-1', text: '抗凝与出血权衡', inferred: true, fact_ids: ['F2'] },
          evidence: [],
          ask_departments: ['呼吸内科'],
        },
      ],
      extra_hints: [],
      data_alerts: [],
      rule_hints: [],
      dept_focus: [],
      mdt_opinion: { block_id: 'b-opinion-1', text: '继续依诺肝素钠抗凝。', inferred: false, fact_ids: [], provenance: 'doctor' },
      source_availability: { lab: 'empty', exam: 'empty', drug_order: 'empty' },
      missing_tables: [],
      gaps: { qc: [], department_checklist: [] },
      warnings: [],
    },
  }
}

describe('AI 医生工作台 V1.5 MDT 接入与临床病历纸 UI', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('WorkstationDocBar 独立展示 MDT 讨论材料一级页签并遵守灰度开关', async () => {
    const wrapper = mount(WorkstationDocBar, {
      props: {
        activeTab: 'mdt',
        showMdtTab: true,
        mdtBadge: { label: '草稿 V1', tone: 'blue' },
      },
    })
    expect(wrapper.get('[data-testid="docbar-tab-mdt"]').text()).toContain('MDT 讨论材料')
    expect(wrapper.get('[data-testid="docbar-mdt-status"]').text()).toBe('草稿 V1')
    expect(wrapper.get('[data-testid="docbar-tab-panorama"]').text()).toContain('患者全景')
    expect(wrapper.get('[data-testid="docbar-tab-panorama"]').text()).not.toContain('MDT')

    await wrapper.setProps({ showMdtTab: false })
    expect(wrapper.find('[data-testid="docbar-tab-mdt"]').exists()).toBe(false)
  })

  it('MdtMaterialView 嵌入式临床病历纸支持签署后同源 JSON 导出、分章复制与双实线分层', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    })
    vi.mocked(getMdtDraft).mockResolvedValueOnce(signedDraft())
    vi.mocked(exportMdt).mockResolvedValueOnce(
      new Blob([JSON.stringify({ non_electronic_signature: true })], { type: 'application/json' }),
    )

    const wrapper = mount(MdtMaterialView, {
      props: { caseRef: identity, materialId: 'M-V15-1', embedded: true },
      global: { stubs: { AModal: { props: ['open'], template: '<div v-if="open"><slot /></div>' } } },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="mdt-tier-divider"]').exists()).toBe(true)
    await wrapper.get('[data-testid="mdt-copy-section-2"]').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledTimes(1)
    expect(writeText.mock.calls[0][0]).toContain('患者右肺上叶切除术后恢复中。')
    expect(writeText.mock.calls[0][0]).toContain('非电子签名')

    await wrapper.get('[data-testid="mdt-export-json"]').trigger('click')
    await flushPromises()
    expect(exportMdt).toHaveBeenCalledWith(identity, 'M-V15-1', 4, 'json', false)
  })

  it('MdtWorkstationTab 诚实展示 7 态覆盖与标本冲突趋势，并在 404 灰度关闭时回报不可用', async () => {
    vi.mocked(prepareMdt).mockResolvedValueOnce(samplePrepared())
    vi.mocked(listMdtVersions).mockResolvedValueOnce({ materials: [] })
    vi.mocked(fetchLabTrends).mockResolvedValueOnce({
      total_count: 1,
      abnormal_count: 1,
      unmerged_notes: [],
      items: [
        {
          trend_key: 'K|来源冲突（待核）|mmol/L',
          canonical_name: '钾',
          raw_names: ['钾'],
          specimen: '来源冲突（待核）',
          unit: 'mmol/L',
          is_abnormal_series: true,
          point_count: 1,
          points: [],
          numeric_change: '3.12 mmol/L',
          reference_shift: '偏低(L)',
          clinical_direction: '仅展示原值',
          insert_text: '',
          source_document_ids: [],
          warnings: [],
        },
      ],
    })

    const wrapper = mount(MdtWorkstationTab, {
      props: { identity, active: true },
    })
    await flushPromises()

    expect(wrapper.get('[data-testid="mdt-cov-pathology_reports"]').attributes('data-status')).toBe('not_integrated')
    expect(wrapper.get('[data-testid="mdt-lab-trends-rail"]').text()).toContain('来源冲突（待核）')
    expect(wrapper.find('[data-testid="mdt-prepare-sheet"]').exists()).toBe(true)

    // 验证提交生成携带正常字段
    vi.mocked(submitMdt).mockResolvedValueOnce({ job_id: 'J1', material_id: 'M-NEW' })
    await wrapper.get('[data-testid="mdt-prep-confirm-checkbox"]').setValue(true)
    await wrapper.get('[data-testid="mdt-prep-submit-btn"]').trigger('click')
    await flushPromises()
    expect(submitMdt).toHaveBeenCalledTimes(1)

    // 404 未开放时回报 available: false
    vi.mocked(prepareMdt).mockRejectedValueOnce(new MdtPrepareError('未开放', 404))
    vi.mocked(listMdtVersions).mockResolvedValueOnce({ materials: [] })
    await wrapper.setProps({ identity: { ...identity, visit_id: 'SYN-V02' } })
    await flushPromises()
    const statusEvents = wrapper.emitted('status-change') || []
    expect(statusEvents[statusEvents.length - 1]?.[0]).toMatchObject({ available: false })
    expect(wrapper.find('[data-testid="mdt-workstation-blocked"]').exists()).toBe(true)
  })
})
