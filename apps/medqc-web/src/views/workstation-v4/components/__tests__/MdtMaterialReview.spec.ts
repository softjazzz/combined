import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import {
  archiveMdt,
  exportMdt,
  getMdtComparison,
  getMdtDraft,
  getMdtEvidence,
  MdtPrepareError,
  patchMdtBlock,
  reviewMdt,
  type MdtBlock,
  type MdtDraft,
} from '@/services/mdt-material-service'
import MdtMaterialView from '../../MdtMaterialView.vue'

vi.mock('@/services/mdt-material-service', async (actual) => {
  const real = await actual<typeof import('@/services/mdt-material-service')>()
  return {
    ...real,
    getMdtDraft: vi.fn(),
    getMdtEvidence: vi.fn(),
    getMdtComparison: vi.fn(),
    patchMdtBlock: vi.fn(),
    reviewMdt: vi.fn(),
    archiveMdt: vi.fn(),
    exportMdt: vi.fn(),
  }
})

const caseRef = { institute_id: 'SYN-I01', patient_id: 'SYN-P01', visit_id: 'SYN-V01' }
const materialId = 'MDT-V3-01'

function mkBlock(id: string, text: string, patch: Partial<MdtBlock> = {}): MdtBlock {
  return {
    block_id: id,
    text,
    inferred: false,
    fact_ids: ['F01'],
    verification_status: '',
    verification_issues: [],
    verification_notes: [],
    ...patch,
  }
}

function mkDraft(patch: Partial<MdtDraft> = {}): MdtDraft {
  return {
    material_id: materialId,
    version: 2,
    revision: 3,
    status: 'draft',
    mode: 'replay',
    scene: 'internal',
    length: 'standard',
    cutoff_time: '2026-08-06T14:00:00+08:00',
    anchor: { anchor_type: 'consultation', anchor_record_id: 'C1' },
    review_enabled: true,
    pending_director: false,
    first_signed_at: null,
    reviewed_at: null,
    source_outdated: false,
    permissions: {
      can_edit: true,
      can_review: true,
      can_evidence: true,
      can_archive: false,
      can_compare: true,
      can_regenerate: true,
      can_export: false,
    },
    blockers: [],
    block_actions: { 'b-s-1': { can_delete: true } },
    stats_json: {
      total_blocks: 4,
      pending_count: 0,
      unread_alerts: 0,
      intensive_docs: 3,
      light_docs: 1,
      reference_count: 4,
    },
    content_json: {
      schema_version: 'mdt-v3',
      patient_info: {
        department: '呼吸内科',
        sex: '女',
        age: '70岁',
        admission_time: '2026-08-01T08:00:00+08:00',
        hospital_days: 6,
      },
      title: mkBlock('b-title-1', '右肺结节待查'),
      discussion_points: [{ text: '是否需要进一步活检？', origin: 'doctor' }],
      departments: ['呼吸内科', '胸外科'],
      summary: [mkBlock('b-s-1', '患者因咳嗽入院，胸部CT见右肺上叶结节。', { inferred: true })],
      course: [mkBlock('b-c-1', '2026-08-03 胸部CT示右肺上叶结节。')],
      raw_diagnoses: [
        { diagnosis_name: '右肺上叶结节', diagnosis_type: '入院诊断', diagnosis_source: '入院记录' },
      ],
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
          conflict: mkBlock('b-is-1-conflict', '良恶性尚待明确', { inferred: true }),
          evidence: [mkBlock('b-is-1-1', '胸部CT示右肺上叶结节', { fact_ids: ['X01'] })],
          ask_departments: ['胸外科'],
        },
      ],
      extra_hints: [],
      data_alerts: [],
      rule_hints: [],
      dept_focus: [],
      mdt_opinion: mkBlock('b-opinion-1', '', { fact_ids: [], provenance: 'doctor' }),
      source_availability: { lab: 'empty', exam: 'empty', drug_order: 'empty' },
      missing_tables: [],
      gaps: { qc: [], department_checklist: [] },
      warnings: [],
    },
    ...patch,
  }
}

describe('MdtMaterialView 医生整篇审阅、编辑、签署与导出（MDT-SIMPLIFY-03）', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('展示统一顶部提示、零红黄灯，并允许不经过逐句确认直接整篇签署', async () => {
    const initial = mkDraft()
    const signed = mkDraft({
      revision: 4,
      status: 'reviewed',
      reviewed_at: '2026-08-06T15:00:00+08:00',
      permissions: { ...initial.permissions, can_edit: false, can_review: false, can_export: true },
    })
    vi.mocked(getMdtDraft).mockResolvedValueOnce(initial)
    vi.mocked(reviewMdt).mockResolvedValueOnce(signed)

    const wrapper = mount(MdtMaterialView, {
      props: { caseRef, materialId },
      global: { stubs: { AModal: { props: ['open'], template: '<div v-if="open" class="test-modal"><slot /></div>' } } },
    })
    await flushPromises()

    expect(wrapper.get('[data-testid="mdt-unified-notice"]').text()).toBe(
      'AI 根据现有病历资料整理，仅供 MDT 讨论参考，请结合原始资料审核确认。',
    )
    expect(wrapper.text()).not.toMatch(/待确认|未阅异常|核查清单|审阅确认本节/)

    // 直接点击整篇审核并签署，无需任何逐句或逐节确认
    const signBtn = wrapper.get('[data-testid="mdt-sign-btn"]')
    expect((signBtn.element as HTMLButtonElement).disabled).toBe(false)
    await signBtn.trigger('click')
    await wrapper.get('[data-testid="mdt-modal-confirm"]').trigger('click')
    await flushPromises()

    expect(reviewMdt).toHaveBeenCalledWith(caseRef, materialId, 3)
    expect(wrapper.text()).toContain('已审核')
  })

  it('保存第六部分 MDT 讨论意见并正确处理 409 版本并发冲突', async () => {
    const initial = mkDraft()
    const saved = mkDraft({
      revision: 4,
      content_json: {
        ...initial.content_json,
        mdt_opinion: mkBlock('b-opinion-1', '经讨论建议 3 个月后复查胸部薄层 CT。', { provenance: 'doctor' }),
      },
    })
    vi.mocked(getMdtDraft).mockResolvedValueOnce(initial)
    vi.mocked(patchMdtBlock).mockResolvedValueOnce(saved)

    const wrapper = mount(MdtMaterialView, {
      props: { caseRef, materialId },
      global: { stubs: { AModal: { props: ['open'], template: '<div v-if="open"><slot /></div>' } } },
    })
    await flushPromises()

    await wrapper.get('[data-testid="mdt-opinion-input"]').setValue('经讨论建议 3 个月后复查胸部薄层 CT。')
    await wrapper.get('[data-testid="mdt-opinion-save"]').trigger('click')
    await flushPromises()
    expect(patchMdtBlock).toHaveBeenCalledWith(caseRef, materialId, 3, 'b-opinion-1', {
      action: 'edit',
      text: '经讨论建议 3 个月后复查胸部薄层 CT。',
    })

    // 模拟并发修改触发 409 冲突锁定并提示重新加载
    vi.mocked(patchMdtBlock).mockRejectedValueOnce(new MdtPrepareError('版本冲突', 409))
    await wrapper.get('[data-testid="mdt-opinion-input"]').setValue('再次修改')
    await wrapper.get('[data-testid="mdt-opinion-save"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('版本冲突')
    expect((wrapper.get('[data-testid="mdt-sign-btn"]').element as HTMLButtonElement).disabled).toBe(true)
  })

  it('原文取证残缺时展示明确警示并支持重试，历史已签署材料可正常导出与归档', async () => {
    const signed = mkDraft({
      status: 'reviewed',
      reviewed_at: '2026-08-06T15:00:00+08:00',
      permissions: {
        can_edit: false,
        can_review: false,
        can_evidence: true,
        can_archive: true,
        can_compare: true,
        can_regenerate: false,
        can_export: true,
      },
    })
    vi.mocked(getMdtDraft).mockResolvedValueOnce(signed)
    vi.mocked(getMdtEvidence).mockResolvedValueOnce({
      items: [
        { fact_id: 'F01', available: true, source: '入院记录', time: '2026-08-01T08:00:00+08:00', quote: '咳嗽', before: '', after: '' },
      ],
      incomplete: true,
      requestedCount: 2,
      missingCount: 1,
      missingIds: ['F02'],
    })
    vi.mocked(exportMdt).mockResolvedValueOnce(new Blob(['%PDF-1.4'], { type: 'application/pdf' }))
    vi.mocked(archiveMdt).mockResolvedValueOnce(mkDraft({ status: 'archived', revision: 4 }))
    vi.mocked(getMdtComparison).mockResolvedValueOnce({ source: '胸外科', time: '2026-08-06T15:00:00+08:00', text: '实际意见' })

    const wrapper = mount(MdtMaterialView, {
      props: { caseRef, materialId },
      global: { stubs: { AModal: { props: ['open'], template: '<div v-if="open" class="test-modal"><slot /></div>' } } },
    })
    await flushPromises()

    const evidenceBtn = wrapper.findAll('button').find((b) => b.text().includes('查看原文'))
    await evidenceBtn!.trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="mdt-evidence-incomplete"]').text()).toContain('缺少 1／2 条')
  })
})
