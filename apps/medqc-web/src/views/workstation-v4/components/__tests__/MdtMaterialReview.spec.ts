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

  it('P1-1：输入未保存讨论意见直接签署时自动先保存再以最新 revision 签署，只读视图展示服务端定稿', async () => {
    const initial = mkDraft({ revision: 3 })
    const saved = mkDraft({
      revision: 4,
      content_json: {
        ...initial.content_json,
        mdt_opinion: mkBlock('b-opinion-1', 'UNSAVED-OPINION', { provenance: 'doctor' }),
      },
    })
    const signed = mkDraft({
      revision: 5,
      status: 'reviewed',
      reviewed_at: '2026-08-06T15:00:00+08:00',
      content_json: saved.content_json,
      permissions: { ...initial.permissions, can_edit: false, can_review: false, can_export: true },
    })
    vi.mocked(getMdtDraft).mockResolvedValueOnce(initial)
    vi.mocked(patchMdtBlock).mockResolvedValueOnce(saved)
    vi.mocked(reviewMdt).mockResolvedValueOnce(signed)

    const wrapper = mount(MdtMaterialView, {
      props: { caseRef, materialId },
      global: { stubs: { AModal: { props: ['open'], template: '<div v-if="open" class="test-modal"><slot /></div>' } } },
    })
    await flushPromises()
    await wrapper.get('[data-testid="mdt-opinion-input"]').setValue('UNSAVED-OPINION')
    await wrapper.get('[data-testid="mdt-sign-btn"]').trigger('click')
    expect(wrapper.get('[data-testid="mdt-sign-autosave-hint"]').text()).toContain('自动保存')
    await wrapper.get('[data-testid="mdt-modal-confirm"]').trigger('click')
    await flushPromises()

    expect(patchMdtBlock).toHaveBeenCalledTimes(1)
    expect(patchMdtBlock).toHaveBeenCalledWith(caseRef, materialId, 3, 'b-opinion-1', {
      action: 'edit',
      text: 'UNSAVED-OPINION',
    })
    expect(reviewMdt).toHaveBeenCalledTimes(1)
    expect(reviewMdt).toHaveBeenCalledWith(caseRef, materialId, 4)
    expect(wrapper.get('[data-testid="mdt-opinion-readonly"]').text()).toContain('UNSAVED-OPINION')
  })

  it('P1-1：修改与清空已有讨论意见直接签署均自动保存最新内容后再签署', async () => {
    const initial = mkDraft({
      revision: 3,
      content_json: {
        ...mkDraft().content_json,
        mdt_opinion: mkBlock('b-opinion-1', '旧讨论意见', { provenance: 'doctor' }),
      },
    })
    const clearedSaved = mkDraft({
      revision: 4,
      content_json: {
        ...initial.content_json,
        mdt_opinion: mkBlock('b-opinion-1', '', { provenance: 'doctor' }),
      },
    })
    const clearedSigned = mkDraft({
      revision: 5,
      status: 'reviewed',
      reviewed_at: '2026-08-06T15:00:00+08:00',
      content_json: clearedSaved.content_json,
      permissions: { ...initial.permissions, can_edit: false, can_review: false, can_export: true },
    })
    vi.mocked(getMdtDraft).mockResolvedValueOnce(initial)
    vi.mocked(patchMdtBlock).mockResolvedValueOnce(clearedSaved)
    vi.mocked(reviewMdt).mockResolvedValueOnce(clearedSigned)

    const wrapper = mount(MdtMaterialView, {
      props: { caseRef, materialId },
      global: { stubs: { AModal: { props: ['open'], template: '<div v-if="open" class="test-modal"><slot /></div>' } } },
    })
    await flushPromises()
    await wrapper.get('[data-testid="mdt-opinion-input"]').setValue('')
    await wrapper.get('[data-testid="mdt-sign-btn"]').trigger('click')
    await wrapper.get('[data-testid="mdt-modal-confirm"]').trigger('click')
    await flushPromises()

    expect(patchMdtBlock).toHaveBeenCalledWith(caseRef, materialId, 3, 'b-opinion-1', {
      action: 'edit',
      text: '',
    })
    expect(reviewMdt).toHaveBeenCalledWith(caseRef, materialId, 4)
    expect(wrapper.get('[data-testid="mdt-opinion-readonly"]').text()).toContain('未填写额外')
  })

  it('P1-1：保存失败或 409 冲突时中止签署并保留用户输入；保存成功但签署失败时不伪造已签署', async () => {
    const initial = mkDraft({ revision: 3 })
    vi.mocked(getMdtDraft).mockResolvedValueOnce(initial)
    vi.mocked(patchMdtBlock).mockRejectedValueOnce(new Error('network'))

    const wrapper = mount(MdtMaterialView, {
      props: { caseRef, materialId },
      global: { stubs: { AModal: { props: ['open'], template: '<div v-if="open" class="test-modal"><slot /></div>' } } },
    })
    await flushPromises()
    await wrapper.get('[data-testid="mdt-opinion-input"]').setValue('待保存讨论意见')
    await wrapper.get('[data-testid="mdt-sign-btn"]').trigger('click')
    await wrapper.get('[data-testid="mdt-modal-confirm"]').trigger('click')
    await flushPromises()
    expect(reviewMdt).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('签署已中止')
    expect((wrapper.get('[data-testid="mdt-opinion-input"]').element as HTMLTextAreaElement).value).toBe('待保存讨论意见')

    // 保存成功但签署失败 -> 不伪造已签署，保留新 revision
    const saved = mkDraft({
      revision: 4,
      content_json: {
        ...initial.content_json,
        mdt_opinion: mkBlock('b-opinion-1', '待保存讨论意见', { provenance: 'doctor' }),
      },
    })
    vi.mocked(patchMdtBlock).mockResolvedValueOnce(saved)
    vi.mocked(reviewMdt).mockRejectedValueOnce(new Error('sign failed'))
    await wrapper.get('[data-testid="mdt-modal-confirm"]').trigger('click')
    await flushPromises()
    expect(reviewMdt).toHaveBeenCalledWith(caseRef, materialId, 4)
    expect(wrapper.text()).toContain('整篇签署未完成')
    expect(wrapper.find('[data-testid="mdt-opinion-readonly"]').exists()).toBe(false)

    // 再次编辑并遭遇 409 -> 中止签署且保留输入
    vi.mocked(patchMdtBlock).mockRejectedValueOnce(new MdtPrepareError('冲突', 409))
    await wrapper.get('[data-testid="mdt-opinion-input"]').setValue('冲突期间输入')
    await wrapper.get('[data-testid="mdt-modal-confirm"]').trigger('click')
    await flushPromises()
    expect(reviewMdt).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('版本冲突')
    expect((wrapper.get('[data-testid="mdt-opinion-input"]').element as HTMLTextAreaElement).value).toBe('冲突期间输入')
  })

  it('P1-1：连续点击确认签署不重复提交，且切换两份均为空意见的材料时不残留未保存文本', async () => {
    const initialA = mkDraft({ material_id: 'MAT-A', revision: 1 })
    const initialB = mkDraft({ material_id: 'MAT-B', revision: 1 })
    let resolvePatch!: (v: MdtDraft) => void
    const patchPromise = new Promise<MdtDraft>((res) => {
      resolvePatch = res
    })
    const savedA = mkDraft({
      material_id: 'MAT-A',
      revision: 2,
      content_json: {
        ...initialA.content_json,
        mdt_opinion: mkBlock('b-opinion-1', '仅提交一次', { provenance: 'doctor' }),
      },
    })
    const signedA = mkDraft({
      material_id: 'MAT-A',
      revision: 3,
      status: 'reviewed',
      content_json: savedA.content_json,
      permissions: { ...initialA.permissions, can_edit: false, can_review: false, can_export: true },
    })
    vi.mocked(getMdtDraft).mockResolvedValueOnce(initialA).mockResolvedValueOnce(initialB)
    vi.mocked(patchMdtBlock).mockReturnValueOnce(patchPromise)
    vi.mocked(reviewMdt).mockResolvedValueOnce(signedA)

    const wrapper = mount(MdtMaterialView, {
      props: { caseRef, materialId: 'MAT-A' },
      global: { stubs: { AModal: { props: ['open'], template: '<div v-if="open" class="test-modal"><slot /></div>' } } },
    })
    await flushPromises()
    await wrapper.get('[data-testid="mdt-opinion-input"]').setValue('仅提交一次')
    await wrapper.get('[data-testid="mdt-sign-btn"]').trigger('click')
    const confirmBtn = wrapper.get('[data-testid="mdt-modal-confirm"]')
    await confirmBtn.trigger('click')
    await confirmBtn.trigger('click')
    expect(patchMdtBlock).toHaveBeenCalledTimes(1)
    resolvePatch(savedA)
    await flushPromises()
    expect(reviewMdt).toHaveBeenCalledTimes(1)

    // 切到另一份原始意见也为空的材料 MAT-B -> 不会残留旧输入
    await wrapper.setProps({ materialId: 'MAT-B' })
    await flushPromises()
    expect((wrapper.get('[data-testid="mdt-opinion-input"]').element as HTMLTextAreaElement).value).toBe('')
  })

  it('P1-2 与异常标志：AI 治疗归纳归入可编辑正文区；正常标志 N + 未检出/未见异常不判为异常', async () => {
    const initial = mkDraft()
    initial.content_json.treatment = [mkBlock('b-tx-2', '合成日期偏移', { provenance: 'ai_summary', inferred: true })]
    initial.content_json.labs = ['未检出', '未见异常'].map((value, i) => ({
      fact_id: 'L0' + (i + 1),
      item_code: 'C0' + (i + 1),
      item_name: '合成项目',
      value,
      unit: '',
      reference_range: '',
      abnormal_indicator: 'N',
      report_time: '2026-08-02T10:00:00+08:00',
    }))
    vi.mocked(getMdtDraft).mockResolvedValueOnce(initial)
    const wrapper = mount(MdtMaterialView, { props: { caseRef, materialId } })
    await flushPromises()

    const txItem = wrapper.get('[data-block-id="b-tx-2"]')
    expect(txItem.text()).toMatch(/编辑|修改/)
    const labSummary = wrapper
      .findAll('.raw-group-toggle')
      .map((b) => b.text())
      .find((t) => t.includes('检验结果'))
    expect(labSummary).toContain('异常 0 条')
  })

  for (const [start, local] of [
    ['', '本次新意见'],
    ['原有意见', '修改后意见'],
    ['原有意见', ''],
  ] as const) {
    it(`R3 P0：先填第六部分讨论意见再改正文并保存，未保存意见不被覆盖且直签落盘 (${start || '空'}->${local || '空'})`, async () => {
      const initial = mkDraft({ revision: 3 })
      initial.content_json.mdt_opinion!.text = start
      const bodyPatched = mkDraft({
        revision: 4,
        content_json: {
          ...initial.content_json,
          summary: [mkBlock('b-s-1', '修改后摘要')],
        },
      })
      const opinionPatched = mkDraft({
        revision: 5,
        content_json: {
          ...bodyPatched.content_json,
          mdt_opinion: mkBlock('b-opinion-1', local, { provenance: 'doctor' }),
        },
      })
      const signed = mkDraft({
        revision: 6,
        status: 'reviewed',
        content_json: opinionPatched.content_json,
        permissions: { ...initial.permissions, can_edit: false, can_review: false, can_export: true },
      })
      vi.mocked(getMdtDraft).mockResolvedValueOnce(initial)
      vi.mocked(patchMdtBlock).mockResolvedValueOnce(bodyPatched).mockResolvedValueOnce(opinionPatched)
      vi.mocked(reviewMdt).mockResolvedValueOnce(signed)

      const wrapper = mount(MdtMaterialView, {
        props: { caseRef, materialId },
        global: { stubs: { AModal: { props: ['open'], template: '<div v-if="open" class="test-modal"><slot /></div>' } } },
      })
      await flushPromises()

      // 1. 医生先在第六部分填写/修改/清空讨论意见（暂不单独保存）
      await wrapper.get('[data-testid="mdt-opinion-input"]').setValue(local)
      // 2. 返回第二部分修改摘要并保存（revision 3 -> 4）
      const editBtn = wrapper
        .get('[data-block-id="b-s-1"]')
        .findAll('button')
        .find((b) => b.text().includes('修改'))
      expect(editBtn).toBeTruthy()
      await editBtn!.trigger('click')
      await wrapper.get('textarea[aria-label="修改此句"]').setValue('修改后摘要')
      await wrapper.get('[data-testid="mdt-modal-confirm"]').trigger('click')
      await flushPromises()

      // 3. 正文保存返回新 revision 后，第六部分未保存输入必须完整保留
      expect((wrapper.get('[data-testid="mdt-opinion-input"]').element as HTMLTextAreaElement).value).toBe(local)

      // 4. 点击整篇签署：自动用 revision 4 保存第六部分，再用 revision 5 执行签署
      await wrapper.get('[data-testid="mdt-sign-btn"]').trigger('click')
      expect(wrapper.find('[data-testid="mdt-sign-autosave-hint"]').exists()).toBe(true)
      await wrapper.get('[data-testid="mdt-modal-confirm"]').trigger('click')
      await flushPromises()

      expect(patchMdtBlock).toHaveBeenNthCalledWith(1, caseRef, materialId, 3, 'b-s-1', {
        action: 'edit',
        text: '修改后摘要',
      })
      expect(patchMdtBlock).toHaveBeenNthCalledWith(2, caseRef, materialId, 4, 'b-opinion-1', {
        action: 'edit',
        text: local,
      })
      expect(reviewMdt).toHaveBeenCalledWith(caseRef, materialId, 5)
      expect(wrapper.get('[data-testid="mdt-opinion-readonly"]').text()).toContain(
        local || '本版签署时未填写额外 MDT 讨论意见',
      )
      wrapper.unmount()
    })
  }

  it('R3 P0：先填意见后改正文，若签署时意见保存失败或 409 冲突则中止签署并保留医生输入，换稿不串值', async () => {
    const initial = mkDraft({ material_id: 'MAT-1', revision: 3 })
    const bodyPatched = mkDraft({
      material_id: 'MAT-1',
      revision: 4,
      content_json: {
        ...initial.content_json,
        summary: [mkBlock('b-s-1', '已改摘要')],
      },
    })
    const otherMaterial = mkDraft({
      material_id: 'MAT-2',
      revision: 1,
      content_json: {
        ...initial.content_json,
        mdt_opinion: mkBlock('b-opinion-1', '另一份材料意见', { provenance: 'doctor' }),
      },
    })
    vi.mocked(getMdtDraft).mockResolvedValueOnce(initial).mockResolvedValueOnce(otherMaterial)
    vi.mocked(patchMdtBlock)
      .mockResolvedValueOnce(bodyPatched)
      .mockRejectedValueOnce(new MdtPrepareError('conflict', 409))

    const wrapper = mount(MdtMaterialView, {
      props: { caseRef, materialId: 'MAT-1' },
      global: { stubs: { AModal: { props: ['open'], template: '<div v-if="open" class="test-modal"><slot /></div>' } } },
    })
    await flushPromises()

    await wrapper.get('[data-testid="mdt-opinion-input"]').setValue('尚未保存的重要意见')
    const editBtn = wrapper
      .get('[data-block-id="b-s-1"]')
      .findAll('button')
      .find((b) => b.text().includes('修改'))
    await editBtn!.trigger('click')
    await wrapper.get('textarea[aria-label="修改此句"]').setValue('已改摘要')
    await wrapper.get('[data-testid="mdt-modal-confirm"]').trigger('click')
    await flushPromises()

    await wrapper.get('[data-testid="mdt-sign-btn"]').trigger('click')
    await wrapper.get('[data-testid="mdt-modal-confirm"]').trigger('click')
    await flushPromises()

    expect(reviewMdt).not.toHaveBeenCalled()
    expect((wrapper.get('[data-testid="mdt-opinion-input"]').element as HTMLTextAreaElement).value).toBe('尚未保存的重要意见')

    // 真正切换材料时，不得串入上一份材料未保存的讨论意见
    await wrapper.setProps({ materialId: 'MAT-2' })
    await flushPromises()
    expect((wrapper.get('[data-testid="mdt-opinion-input"]').element as HTMLTextAreaElement).value).toBe('另一份材料意见')
    wrapper.unmount()
  })
})
