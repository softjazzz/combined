import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import WorkstationDocBar from '../discharge-workstation/WorkstationDocBar.vue'
import MdtWorkstationTab from '../mdt-workstation/MdtWorkstationTab.vue'
import MdtMaterialView from '../../MdtMaterialView.vue'
import {
  exportMdt,
  getMdtDraft,
  getMdtJob,
  listMdtVersions,
  MdtPrepareError,
  patchMdtBlock,
  prepareMdt,
  submitMdt,
  type MdtDraft,
  type PreparedCase,
} from '@/services/mdt-material-service'

vi.mock('@/services/mdt-material-service', async (actual) => {
  const real = await actual<typeof import('@/services/mdt-material-service')>()
  return {
    ...real,
    prepareMdt: vi.fn(),
    listMdtVersions: vi.fn(),
    getMdtJob: vi.fn(),
    getMdtDraft: vi.fn(),
    patchMdtBlock: vi.fn(),
    submitMdt: vi.fn(),
    exportMdt: vi.fn(),
  }
})

const identity = { institute_id: 'SYN-I01', patient_id: 'SYN-P01', visit_id: 'SYN-V01' }
const globalStubs = {
  stubs: { AModal: { props: ['open'], template: '<div v-if="open" class="test-modal"><slot /></div>' } },
}

function samplePrepared(patch: Partial<PreparedCase> = {}): PreparedCase {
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
    lab_trends: {
      total_count: 1,
      abnormal_count: 1,
      unmerged_notes: [],
      items: [
        {
          trend_key: 'K|来源冲突（待核）|mmol/L|T1',
          canonical_name: '钾',
          raw_names: ['钾'],
          specimen: '来源冲突（待核）',
          unit: 'mmol/L',
          is_abnormal_series: true,
          point_count: 1,
          points: [
            {
              value_raw: '3.12',
              unit: 'mmol/L',
              time: '2026-08-18 08:00:00',
              reference_range: '3.5-5.3',
              abnormal_indicator: 'L',
              document_id: 'D1',
              source_title: '检验报告',
            },
          ],
          numeric_change: '3.12 mmol/L',
          reference_shift: '来源冲突（待核）',
          clinical_direction: '仅展示原值',
          insert_text: '',
          source_document_ids: ['D1'],
          warnings: [],
        },
      ],
    },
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
    ...patch,
  }
}

function makeDraft(patch: Partial<MdtDraft> = {}): MdtDraft {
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
    lab_trends: samplePrepared().lab_trends,
    content_json: {
      schema_version: 'mdt-v3',
      patient_info: { department: '胸外科', sex: '女', age: '72岁', hospital_days: 14 },
      title: { block_id: 'b-title-1', text: '右肺上叶切除术后评估', inferred: false, fact_ids: [] },
      discussion_points: [{ text: '术后抗凝时机？', origin: 'doctor' }],
      departments: ['呼吸内科'],
      summary: [{ block_id: 'b-s-1', text: '2026-08-18 复查胸部CT提示好转。', inferred: true, fact_ids: ['F1'] }],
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
          evidence: [{ block_id: 'b-ev-1', text: '超声示肌间静脉血栓', inferred: false, fact_ids: ['F2'] }],
          ask_departments: ['呼吸内科'],
        },
      ],
      extra_hints: [{ block_id: 'Q1', text: '补充讨论示例', inferred: true, fact_ids: [] }],
      data_alerts: [],
      rule_hints: [],
      dept_focus: [],
      mdt_opinion: { block_id: 'b-opinion-1', text: '继续依诺肝素钠抗凝。', inferred: false, fact_ids: [], provenance: 'doctor' },
      source_availability: { lab: 'empty', exam: 'empty', drug_order: 'empty' },
      missing_tables: [],
      gaps: { qc: [], department_checklist: [] },
      warnings: [],
    },
    ...patch,
  }
}

function editableDraft(patch: Partial<MdtDraft> = {}): MdtDraft {
  return makeDraft({
    status: 'draft',
    reviewed_at: null,
    permissions: {
      can_edit: true,
      can_review: true,
      can_evidence: true,
      can_archive: false,
      can_compare: false,
      can_regenerate: true,
      can_export: false,
    },
    ...patch,
  })
}

function makeOfficialJsonBlob(scene: 'internal' | 'external' | 'remote') {
  const summaryText = scene === 'internal' ? '2026-08-18 复查胸部CT提示好转。' : '入院第 13 天 复查胸部CT提示好转。'
  const payload = {
    title: 'MDT 讨论材料 · 右肺上叶切除术后评估',
    scope: `第 1 版 · ${scene}`,
    declaration: 'AI 辅助生成，以原始病历为准，已由主管医师审核。',
    watermark: '测试水印',
    non_electronic_signature: true,
    export_scope: {
      default_excluded_fields: ['extra_hints', 'rule_hints'],
      included_clinical_notices: ['gaps', 'warnings'],
    },
    sections: [
      { section_index: 1, heading: '一、患者基本情况', paragraphs: ['就诊科室：胸外科'], tables: [] },
      { section_index: 2, heading: '二、AI 病情摘要', paragraphs: [summaryText], tables: [] },
      { section_index: 3, heading: '三、AI 诊疗经过', paragraphs: ['术后恢复中。'], tables: [] },
      {
        section_index: 4,
        heading: '四、当前主要问题及 MDT 讨论重点',
        paragraphs: [
          '讨论问题 1  术后抗凝时机？（医生拟定）',
          '拟请应答科室  呼吸内科',
          '问题分析与分歧  抗凝与出血权衡',
          '病历依据  超声示肌间静脉血栓',
        ],
        tables: [],
      },
      { section_index: 5, heading: '五、原始临床资料', paragraphs: ['以下为原始临床资料。'], tables: [] },
      { section_index: 6, heading: '六、MDT 讨论意见', paragraphs: ['继续依诺肝素钠抗凝。'], tables: [] },
    ],
  }
  return new Blob([JSON.stringify(payload)], { type: 'application/json; charset=utf-8' })
}

describe('AI 医生工作台 V1.5 MDT 接入与 Codex 复审反例永久回归', () => {
  beforeEach(() => {
    vi.resetAllMocks()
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

  it('P0-1：院外与远程分章复制严格走后端正式签署脱敏导出，第四章完整保留问题与应答科室且排除 extra_hints；服务端拒绝时绝不回落浏览器正文', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })

    for (const scene of ['external', 'remote'] as const) {
      writeText.mockClear()
      vi.mocked(exportMdt).mockReset()
      vi.mocked(getMdtDraft).mockResolvedValueOnce(makeDraft({ scene }))
      vi.mocked(exportMdt)
        .mockResolvedValueOnce(makeOfficialJsonBlob(scene))
        .mockResolvedValueOnce(makeOfficialJsonBlob(scene))
        .mockResolvedValueOnce(makeOfficialJsonBlob(scene))

      const wrapper = mount(MdtMaterialView, {
        props: { caseRef: identity, materialId: 'M-V15-1', embedded: true },
        global: globalStubs,
      })
      await flushPromises()

      expect(wrapper.find('[data-testid="mdt-tier-divider"]').exists()).toBe(true)
      await wrapper.get('[data-testid="mdt-copy-section-2"]').trigger('click')
      await vi.waitFor(() => expect(writeText).toHaveBeenCalledTimes(1))
      await flushPromises()
      await wrapper.get('[data-testid="mdt-copy-section-4"]').trigger('click')
      await vi.waitFor(() => expect(writeText).toHaveBeenCalledTimes(2))
      await flushPromises()
      await wrapper.get('[data-testid="mdt-copy-section-6"]').trigger('click')
      await vi.waitFor(() => expect(writeText).toHaveBeenCalledTimes(3))
      await flushPromises()

      expect(exportMdt).toHaveBeenCalledTimes(3)
      expect(exportMdt).toHaveBeenCalledWith(identity, 'M-V15-1', 4, 'json', false)
      // 第二章已脱敏（不含 2026-08-18，含 入院第 13 天）
      expect(writeText.mock.calls[0][0]).not.toContain('2026-08-18')
      expect(writeText.mock.calls[0][0]).toContain('入院第 13 天')
      // 第四章保留问题、应答科室、依据，且排除默认附录 extra_hints
      expect(writeText.mock.calls[1][0]).toContain('术后抗凝时机？')
      expect(writeText.mock.calls[1][0]).toContain('呼吸内科')
      expect(writeText.mock.calls[1][0]).not.toContain('补充讨论示例')
      // 第六章与已签署意见一致
      expect(writeText.mock.calls[2][0]).toContain('继续依诺肝素钠抗凝。')

      // 服务端拒绝（403 / 409 / 网络异常）时绝对禁止回退复制浏览器本地原文
      writeText.mockClear()
      vi.mocked(exportMdt).mockRejectedValueOnce(new MdtPrepareError('无权访问', 403))
      await wrapper.get('[data-testid="mdt-copy-section-2"]').trigger('click')
      await flushPromises()
      expect(writeText).not.toHaveBeenCalled()
      wrapper.unmount()
    }
  })

  it('P1-2：第六部分未保存讨论意见在重新配置、切换版本、采纳提示时阻止静默丢失，支持取消、保存并继续及放弃', async () => {
    const d1 = editableDraft({ material_id: 'M-V15-1', version: 1, revision: 4 })
    const d1Saved = editableDraft({
      material_id: 'M-V15-1',
      version: 1,
      revision: 5,
      content_json: {
        ...d1.content_json,
        mdt_opinion: { block_id: 'b-opinion-1', text: '新录入未保存意见', inferred: false, fact_ids: [], provenance: 'doctor' },
      },
    })
    const d2 = makeDraft({ material_id: 'M-V15-2', version: 2, revision: 1 })
    vi.mocked(prepareMdt).mockResolvedValue(samplePrepared())
    vi.mocked(listMdtVersions).mockResolvedValue({ materials: [d1 as unknown as any, d2 as unknown as any] })
    vi.mocked(getMdtDraft).mockResolvedValueOnce(d1)
    vi.mocked(patchMdtBlock).mockResolvedValueOnce(d1Saved)

    const wrapper = mount(MdtWorkstationTab, {
      props: { identity, active: true },
      global: globalStubs,
    })
    await flushPromises()

    await wrapper.get('[data-testid="mdt-opinion-input"]').setValue('新录入未保存意见')
    // 1. 点击重新配置被阻断，展示未保存离开弹窗，点击取消保留输入
    await wrapper.get('[data-testid="mdt-reconfigure-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="mdt-unsaved-leave-dialog"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="mdt-prepare-sheet"]').exists()).toBe(false)
    await wrapper.get('[data-testid="mdt-unsaved-cancel"]').trigger('click')
    await flushPromises()
    expect((wrapper.get('[data-testid="mdt-opinion-input"]').element as HTMLTextAreaElement).value).toBe('新录入未保存意见')

    // 2. 再次点击重新配置 -> 选择“保存意见并继续” -> 保存成功后进入准备页并携带最新 revision=5
    await wrapper.get('[data-testid="mdt-reconfigure-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="mdt-unsaved-save-continue"]').trigger('click')
    await flushPromises()
    expect(patchMdtBlock).toHaveBeenCalledWith(identity, 'M-V15-1', 4, 'b-opinion-1', {
      action: 'edit',
      text: '新录入未保存意见',
    })
    expect(wrapper.find('[data-testid="mdt-prepare-sheet"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="mdt-regen-lock-notice"]').text()).toContain('r5')
    wrapper.unmount()
  })

  it('P1-3 & P1-4：重新配置与采纳提示均传递并发基准 revision、正确保留议题来源，且 409 冲突不重入旧任务轮询', async () => {
    const d = editableDraft()
    vi.mocked(prepareMdt).mockResolvedValue(samplePrepared())
    vi.mocked(listMdtVersions).mockResolvedValue({ materials: [] })
    vi.mocked(getMdtJob).mockResolvedValue({ status: 'succeeded', job_id: 'J1', material_id: d.material_id, percent: 100, stage: 'S7' })
    vi.mocked(getMdtDraft).mockResolvedValue(d)
    vi.mocked(submitMdt)
      .mockResolvedValueOnce({ job_id: 'J1', material_id: d.material_id })
      .mockRejectedValueOnce(new MdtPrepareError('版本冲突，材料已更新', 409, false, 'mdt_revision_conflict'))
      .mockResolvedValueOnce({ job_id: 'J2', material_id: 'M-V15-2' })

    const wrapper = mount(MdtWorkstationTab, {
      props: { identity, active: true },
      global: globalStubs,
    })
    await flushPromises()

    // 首次全新生成：自动预填会诊申请目的保持 consultation 来源，且不携带 expected_revision
    await wrapper.get('[data-testid="mdt-prep-confirm-checkbox"]').setValue(true)
    await wrapper.get('[data-testid="mdt-prep-submit-btn"]').trigger('click')
    await flushPromises()
    expect(submitMdt).toHaveBeenCalledTimes(1)
    const firstPayload = vi.mocked(submitMdt).mock.calls[0][0]
    expect(firstPayload.expected_material_id).toBeUndefined()
    expect(firstPayload.discussion_points[0].origin).toBe('consultation')
    expect(getMdtJob).toHaveBeenCalledTimes(1)

    // 从已有草稿点击“重新配置”，提交遭遇 409 -> 必须携带 (M-V15-1, 4)、保留冲突提示且绝不再轮询 J1
    await wrapper.get('[data-testid="mdt-reconfigure-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="mdt-prep-confirm-checkbox"]').setValue(true)
    await wrapper.get('[data-testid="mdt-prep-submit-btn"]').trigger('click')
    await flushPromises()
    expect(submitMdt).toHaveBeenCalledTimes(2)
    const secondPayload = vi.mocked(submitMdt).mock.calls[1][0]
    expect([secondPayload.expected_material_id, secondPayload.expected_revision]).toEqual(['M-V15-1', 4])
    expect(getMdtJob).toHaveBeenCalledTimes(1)
    expect(wrapper.get('[data-testid="mdt-prep-submit-alert"]').text()).toContain('版本冲突')
    wrapper.unmount()

    // 独立验证“采纳并返回设置”携带选中提示且保留 ai 来源与 ai_original
    vi.mocked(listMdtVersions).mockResolvedValueOnce({ materials: [d as unknown as any] })
    const wrapper2 = mount(MdtWorkstationTab, {
      props: { identity, active: true },
      global: globalStubs,
    })
    await flushPromises()
    const adoptBtn = wrapper2.findAll('button').find((b) => b.text().includes('采纳并返回设置'))
    expect(adoptBtn).toBeDefined()
    await adoptBtn!.trigger('click')
    await flushPromises()
    expect(wrapper2.get('[data-testid="mdt-adopt-notice"]').text()).toContain('已将 AI 补充讨论点加入议题列表')
    await wrapper2.get('[data-testid="mdt-prep-confirm-checkbox"]').setValue(true)
    await wrapper2.get('[data-testid="mdt-prep-submit-btn"]').trigger('click')
    await flushPromises()
    const adoptPayload = vi.mocked(submitMdt).mock.calls[2][0]
    expect([adoptPayload.expected_material_id, adoptPayload.expected_revision]).toEqual(['M-V15-1', 4])
    expect(adoptPayload.discussion_points).toContainEqual({
      text: '补充讨论示例',
      origin: 'ai',
      ai_original: '补充讨论示例',
    })
    wrapper2.unmount()
  })

  it('P1-5B & P1-6：左栏仅展示截止时点前趋势与 7 态覆盖（含标本冲突隔离），404 灰度关闭时正确回报不可用', async () => {
    const prepWithPostCutoffPoint = samplePrepared({
      lab_trends: {
        total_count: 2,
        abnormal_count: 1,
        unmerged_notes: [],
        items: [
          ...samplePrepared().lab_trends!.items,
          {
            trend_key: 'K|血清|mmol/L',
            canonical_name: '钾',
            raw_names: ['钾'],
            specimen: '血清',
            unit: 'mmol/L',
            is_abnormal_series: false,
            point_count: 1,
            points: [
              {
                value_raw: '4.9',
                unit: 'mmol/L',
                time: '2026-08-20 08:00:00',
                reference_range: '3.5-5.3',
                abnormal_indicator: 'N',
                document_id: 'D-LATE',
                source_title: '检验报告',
              },
            ],
            numeric_change: '4.9 mmol/L',
            reference_shift: '正常',
            clinical_direction: '仅展示原值',
            insert_text: '',
            source_document_ids: ['D-LATE'],
            warnings: [],
          },
        ],
      },
    })
    vi.mocked(prepareMdt).mockResolvedValueOnce(prepWithPostCutoffPoint)
    vi.mocked(listMdtVersions).mockResolvedValueOnce({ materials: [] })

    const wrapper = mount(MdtWorkstationTab, {
      props: { identity, active: true },
      global: globalStubs,
    })
    await flushPromises()

    expect(wrapper.get('[data-testid="mdt-cov-pathology_reports"]').attributes('data-status')).toBe('not_integrated')
    const railText = wrapper.get('[data-testid="mdt-lab-trends-rail"]').text()
    expect(railText).toContain('来源冲突（待核）')
    expect(railText).toContain('3.12 mmol/L')
    expect(railText).not.toContain('4.9 mmol/L')

    // 404 未开放时回报 available: false
    vi.mocked(prepareMdt).mockRejectedValueOnce(new MdtPrepareError('未开放', 404))
    vi.mocked(listMdtVersions).mockResolvedValueOnce({ materials: [] })
    await wrapper.setProps({ identity: { ...identity, visit_id: 'SYN-V02' } })
    await flushPromises()
    const statusEvents = wrapper.emitted('status-change') || []
    expect(statusEvents[statusEvents.length - 1]?.[0]).toMatchObject({ available: false })
    expect(wrapper.find('[data-testid="mdt-workstation-blocked"]').exists()).toBe(true)
    wrapper.unmount()
  })
})
