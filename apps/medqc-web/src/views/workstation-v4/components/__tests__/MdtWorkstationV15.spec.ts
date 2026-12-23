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

  it('R2 P1-1A：保存讨论意见返回 409 冲突后点击重新加载受未保存保护，支持复制本地意见、取消保留与明确放弃重载', async () => {
    const v1 = editableDraft()
    const v2 = editableDraft()
    v2.material_id = 'M-V15-2'
    v2.version = 2
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })

    vi.mocked(prepareMdt).mockResolvedValue(samplePrepared())
    vi.mocked(listMdtVersions).mockResolvedValue({
      materials: [
        { job_id: 'J1', material_id: v1.material_id, version: 1, status: 'draft', cutoff_time: v1.cutoff_time, mode: v1.mode, created_at: v1.cutoff_time },
        { job_id: 'J2', material_id: v2.material_id, version: 2, status: 'draft', cutoff_time: v2.cutoff_time, mode: v2.mode, created_at: v2.cutoff_time },
      ],
    })
    vi.mocked(getMdtDraft).mockImplementation(async (_ref, mid) => (mid === v2.material_id ? v2 : v1))
    vi.mocked(patchMdtBlock).mockRejectedValueOnce(new MdtPrepareError('版本冲突', 409, false, 'mdt_revision_conflict'))

    const wrapper = mount(MdtWorkstationTab, { props: { identity, active: true }, global: globalStubs })
    await flushPromises()

    await wrapper.get('[data-testid="mdt-opinion-input"]').setValue('合成尚未保存的本地意见')
    await wrapper.get('[data-testid="mdt-opinion-save"]').trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('版本冲突')
    expect(vi.mocked(getMdtDraft)).toHaveBeenCalledTimes(1)

    // 点击冲突提示中的重新加载，必须弹出未保存保护弹窗且不提供强制覆盖保存
    await wrapper.get('[data-testid="mdt-conflict-reload"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="mdt-unsaved-leave-dialog"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="mdt-unsaved-save-continue"]').exists()).toBe(false)
    expect(vi.mocked(getMdtDraft)).toHaveBeenCalledTimes(1)

    // 复制当前本地意见
    await wrapper.get('[data-testid="mdt-unsaved-copy-local"]').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenCalledWith('合成尚未保存的本地意见')
    expect(wrapper.find('[data-testid="mdt-unsaved-copy-status"]').text()).toContain('已复制')

    // 取消后留在当前页，本地输入完整保留
    await wrapper.get('[data-testid="mdt-unsaved-cancel"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="mdt-unsaved-leave-dialog"]').exists()).toBe(false)
    expect((wrapper.get('[data-testid="mdt-opinion-input"]').element as HTMLTextAreaElement).value).toBe('合成尚未保存的本地意见')
    expect(vi.mocked(getMdtDraft)).toHaveBeenCalledTimes(1)

    // 再次点击重新加载并明确放弃，才允许重新拉取服务端版本
    await wrapper.get('[data-testid="mdt-conflict-reload"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="mdt-unsaved-discard-continue"]').trigger('click')
    await flushPromises()
    expect(vi.mocked(getMdtDraft)).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('R2 P1-1B：保存讨论意见返回 409 冲突后切换历史版本受未保存保护，取消后还原版本选择并保留本地输入', async () => {
    const v1 = editableDraft()
    const v2 = editableDraft()
    v2.material_id = 'M-V15-2'
    v2.version = 2

    vi.mocked(prepareMdt).mockResolvedValue(samplePrepared())
    vi.mocked(listMdtVersions).mockResolvedValue({
      materials: [
        { job_id: 'J1', material_id: v1.material_id, version: 1, status: 'draft', cutoff_time: v1.cutoff_time, mode: v1.mode, created_at: v1.cutoff_time },
        { job_id: 'J2', material_id: v2.material_id, version: 2, status: 'draft', cutoff_time: v2.cutoff_time, mode: v2.mode, created_at: v2.cutoff_time },
      ],
    })
    vi.mocked(getMdtDraft).mockImplementation(async (_ref, mid) => (mid === v2.material_id ? v2 : v1))
    vi.mocked(patchMdtBlock).mockRejectedValueOnce(new MdtPrepareError('版本冲突', 409, false, 'mdt_revision_conflict'))

    const wrapper = mount(MdtWorkstationTab, { props: { identity, active: true }, global: globalStubs })
    await flushPromises()

    await wrapper.get('[data-testid="mdt-opinion-input"]').setValue('合成尚未保存的本地意见')
    await wrapper.get('[data-testid="mdt-opinion-save"]').trigger('click')
    await flushPromises()

    const selectEl = wrapper.get('select[aria-label="切换 MDT 版本"]')
    await selectEl.setValue(v2.material_id)
    await flushPromises()

    expect(wrapper.find('[data-testid="mdt-unsaved-leave-dialog"]').exists()).toBe(true)
    expect(vi.mocked(getMdtDraft)).toHaveBeenCalledTimes(1)
    expect((selectEl.element as HTMLSelectElement).value).toBe(v1.material_id)

    await wrapper.get('[data-testid="mdt-unsaved-cancel"]').trigger('click')
    await flushPromises()
    expect((wrapper.get('[data-testid="mdt-opinion-input"]').element as HTMLTextAreaElement).value).toBe('合成尚未保存的本地意见')

    // 明确放弃后才切换到 V2
    await selectEl.setValue(v2.material_id)
    await flushPromises()
    await wrapper.get('[data-testid="mdt-unsaved-discard-continue"]').trigger('click')
    await flushPromises()
    expect(vi.mocked(getMdtDraft)).toHaveBeenLastCalledWith(identity, v2.material_id)
    wrapper.unmount()
  })

  it('R2 P1-2A：历史稿重新配置时目标取材失败或范围不匹配严禁提交，重试保持原稿范围且成功后按原稿时点与锚点提交', async () => {
    const historicalDraft = editableDraft()
    historicalDraft.cutoff_time = '2026-08-18T08:00:00+08:00'
    historicalDraft.anchor = { anchor_type: 'consultation', anchor_record_id: 'C0' }

    const historicalPrepared = samplePrepared({
      source_token: 'tok-hist-c0',
      selected: {
        mode: 'replay',
        cutoff_time: '2026-08-18T08:00:00+08:00',
        anchor: { anchor_type: 'consultation', anchor_record_id: 'C0' },
      },
    })

    vi.mocked(prepareMdt)
      .mockResolvedValueOnce(samplePrepared())
      .mockRejectedValueOnce(new MdtPrepareError('历史取材读取失败', 500))
      .mockResolvedValueOnce(samplePrepared()) // 返回不匹配的最新范围，仍应禁止提交
      .mockResolvedValueOnce(historicalPrepared)
    vi.mocked(listMdtVersions).mockResolvedValue({
      materials: [
        {
          job_id: 'J1',
          material_id: historicalDraft.material_id,
          version: historicalDraft.version,
          status: 'draft',
          cutoff_time: historicalDraft.cutoff_time,
          mode: historicalDraft.mode,
          created_at: historicalDraft.cutoff_time,
        },
      ],
    })
    vi.mocked(getMdtDraft).mockResolvedValue(historicalDraft)
    vi.mocked(submitMdt).mockResolvedValueOnce({ job_id: 'J-HIST', material_id: 'M-HIST-2' })
    vi.mocked(getMdtJob).mockResolvedValueOnce({ job_id: 'J-HIST', material_id: 'M-HIST-2', status: 'succeeded', stage: 'S7', percent: 100 })

    const wrapper = mount(MdtWorkstationTab, { props: { identity, active: true }, global: globalStubs })
    await flushPromises()

    await wrapper.get('[data-testid="mdt-reconfigure-btn"]').trigger('click')
    await flushPromises()

    // 500 失败后必须禁止提交且不复用前一次最新 prepared
    expect(wrapper.find('[data-testid="mdt-scope-error-card"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="mdt-prep-submit-btn"]').exists()).toBe(false)
    expect(submitMdt).not.toHaveBeenCalled()

    // 点击「重新读取资料」仍保持历史目标范围，且服务端返回不匹配范围时依然阻断提交
    await wrapper.get('[data-testid="mdt-refresh-coverage-btn"]').trigger('click')
    await flushPromises()
    expect(vi.mocked(prepareMdt).mock.calls[2][0]).toMatchObject({
      mode: 'replay',
      cutoff_time: '2026-08-18T08:00:00+08:00',
      anchor_type: 'consultation',
      anchor_record_id: 'C0',
    })
    expect(wrapper.find('[data-testid="mdt-scope-error-card"]').text()).toContain('不一致')
    expect(submitMdt).not.toHaveBeenCalled()

    // 重试读取目标取材范围成功后，提交载荷严格锁定历史时点、锚点与原稿修订号
    await wrapper.get('[data-testid="mdt-retry-target-scope-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="mdt-prep-confirm-checkbox"]').exists()).toBe(true)
    await wrapper.get('[data-testid="mdt-prep-confirm-checkbox"]').setValue(true)
    await wrapper.get('[data-testid="mdt-prep-submit-btn"]').trigger('click')
    await flushPromises()

    expect(submitMdt).toHaveBeenCalledTimes(1)
    expect(vi.mocked(submitMdt).mock.calls[0][0]).toMatchObject({
      cutoff_time: '2026-08-18T08:00:00+08:00',
      anchor: { anchor_type: 'consultation', anchor_record_id: 'C0' },
      expected_material_id: historicalDraft.material_id,
      expected_revision: historicalDraft.revision,
    })
    wrapper.unmount()
  })

  it('R2 P1-2A 正对照：历史取材失败后仅在医生明确点击「改用最新取材范围重新准备」时切换至最新范围并清理旧来源派生议题', async () => {
    const historicalDraft = editableDraft()
    historicalDraft.cutoff_time = '2026-08-18T08:00:00+08:00'
    historicalDraft.anchor = { anchor_type: 'consultation', anchor_record_id: 'C0' }
    historicalDraft.content_json.discussion_points = [
      { text: '医生手工议题保留', origin: 'doctor' },
      { text: '历史会诊议题待清理', origin: 'consultation' },
    ]

    vi.mocked(prepareMdt)
      .mockResolvedValueOnce(samplePrepared())
      .mockRejectedValueOnce(new MdtPrepareError('历史取材读取失败', 500))
      .mockResolvedValueOnce(samplePrepared())
    vi.mocked(listMdtVersions).mockResolvedValue({
      materials: [
        {
          job_id: 'J1',
          material_id: historicalDraft.material_id,
          version: 1,
          status: 'draft',
          cutoff_time: historicalDraft.cutoff_time,
          mode: historicalDraft.mode,
          created_at: historicalDraft.cutoff_time,
        },
      ],
    })
    vi.mocked(getMdtDraft).mockResolvedValue(historicalDraft)
    vi.mocked(submitMdt).mockResolvedValueOnce({ job_id: 'J-NEW', material_id: 'M-NEW' })
    vi.mocked(getMdtJob).mockResolvedValueOnce({ job_id: 'J-NEW', material_id: 'M-NEW', status: 'succeeded', stage: 'S7', percent: 100 })

    const wrapper = mount(MdtWorkstationTab, { props: { identity, active: true }, global: globalStubs })
    await flushPromises()
    await wrapper.get('[data-testid="mdt-reconfigure-btn"]').trigger('click')
    await flushPromises()

    await wrapper.get('[data-testid="mdt-switch-latest-scope-btn"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="mdt-scope-stale-notice"]').exists()).toBe(true)
    await wrapper.get('[data-testid="mdt-prep-confirm-checkbox"]').setValue(true)
    await wrapper.get('[data-testid="mdt-prep-submit-btn"]').trigger('click')
    await flushPromises()

    expect(submitMdt).toHaveBeenCalledTimes(1)
    const submitted = vi.mocked(submitMdt).mock.calls[0][0]
    expect(submitted.cutoff_time).toBe('2026-08-19T20:00:00+08:00')
    expect(submitted.discussion_points).toEqual([{ text: '医生手工议题保留', origin: 'doctor' }])
    wrapper.unmount()
  })

  it('R2 P1-2B：来源过期（source_outdated=true）历史稿重新配置时不自动带入旧会诊或 AI 派生议题，仅保留医生手工议题', async () => {
    const outdated = editableDraft()
    outdated.source_outdated = true
    outdated.content_json.discussion_points = [
      { text: '术后抗凝时机？', origin: 'doctor' },
      { text: '旧会诊目的', origin: 'consultation' },
      { text: '旧 AI 派生议题', origin: 'ai', ai_original: '旧 AI 派生议题' },
    ]

    vi.mocked(prepareMdt).mockResolvedValue(samplePrepared())
    vi.mocked(listMdtVersions).mockResolvedValue({
      materials: [
        {
          job_id: 'J1',
          material_id: outdated.material_id,
          version: 1,
          status: 'draft',
          cutoff_time: outdated.cutoff_time,
          mode: outdated.mode,
          created_at: outdated.cutoff_time,
        },
      ],
    })
    vi.mocked(getMdtDraft).mockResolvedValue(outdated)
    vi.mocked(submitMdt).mockResolvedValueOnce({ job_id: 'J2', material_id: 'M2' })
    vi.mocked(getMdtJob).mockResolvedValueOnce({ job_id: 'J2', material_id: 'M2', status: 'succeeded', stage: 'S7', percent: 100 })

    const wrapper = mount(MdtWorkstationTab, { props: { identity, active: true }, global: globalStubs })
    await flushPromises()
    await wrapper.get('[data-testid="mdt-reconfigure-btn"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="mdt-scope-stale-notice"]').exists()).toBe(true)
    await wrapper.get('[data-testid="mdt-prep-confirm-checkbox"]').setValue(true)
    await wrapper.get('[data-testid="mdt-prep-submit-btn"]').trigger('click')
    await flushPromises()

    const payload = vi.mocked(submitMdt).mock.calls[0][0]
    expect(payload.discussion_points).toEqual([{ text: '术后抗凝时机？', origin: 'doctor' }])
    wrapper.unmount()
  })

  it('R2 P2-1A：生成任务轮询期间禁用刷新资料且刷新调用不中断有效任务，任务完成后正常打开目标草稿', async () => {
    const draft = editableDraft()
    let resolveJob: (val: Awaited<ReturnType<typeof getMdtJob>>) => void = () => {}
    vi.mocked(prepareMdt).mockResolvedValue(samplePrepared())
    vi.mocked(listMdtVersions)
      .mockResolvedValueOnce({ materials: [] })
      .mockResolvedValue({
        materials: [
          {
            job_id: 'J-POLL',
            material_id: draft.material_id,
            version: 1,
            status: 'draft',
            cutoff_time: draft.cutoff_time,
            mode: draft.mode,
            created_at: draft.cutoff_time,
          },
        ],
      })
    vi.mocked(submitMdt).mockResolvedValueOnce({ job_id: 'J-POLL', material_id: draft.material_id })
    vi.mocked(getMdtJob).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveJob = resolve
        }),
    )
    vi.mocked(getMdtDraft).mockResolvedValue(draft)

    const wrapper = mount(MdtWorkstationTab, { props: { identity, active: true }, global: globalStubs })
    await flushPromises()

    await wrapper.get('[data-testid="mdt-prep-confirm-checkbox"]').setValue(true)
    await wrapper.get('[data-testid="mdt-prep-submit-btn"]').trigger('click')
    await flushPromises()

    const refreshBtn = wrapper.get('[data-testid="mdt-refresh-coverage-btn"]')
    expect((refreshBtn.element as HTMLButtonElement).disabled).toBe(true)
    // 即使程序化触发覆盖刷新，也不应中断正在进行的 pollJob
    await (wrapper.vm as { refreshMaterialCoverage: (scope?: object) => Promise<void> }).refreshMaterialCoverage({})
    await flushPromises()

    resolveJob({ job_id: 'J-POLL', material_id: draft.material_id, status: 'succeeded', stage: 'S7', percent: 100 })
    await flushPromises()

    expect(vi.mocked(getMdtDraft)).toHaveBeenCalledWith(identity, draft.material_id)
    expect(wrapper.find('[data-testid="mdt-opinion-input"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('R2 P2-1B：版本列表中失败与生成中任务不得标为草稿或打开，返回最新可读入口自动跳过不可读版本', async () => {
    const v1 = editableDraft()
    vi.mocked(prepareMdt).mockResolvedValue(samplePrepared())
    vi.mocked(listMdtVersions).mockResolvedValue({
      materials: [
        { job_id: 'J3', material_id: 'M-FAIL', version: 3, status: 'failed', cutoff_time: v1.cutoff_time, mode: v1.mode, created_at: v1.cutoff_time },
        { job_id: 'J2', material_id: 'M-RUN', version: 2, status: 'generating', cutoff_time: v1.cutoff_time, mode: v1.mode, created_at: v1.cutoff_time },
        { job_id: 'J1', material_id: v1.material_id, version: 1, status: 'draft', cutoff_time: v1.cutoff_time, mode: v1.mode, created_at: v1.cutoff_time },
      ],
    })
    vi.mocked(getMdtDraft).mockResolvedValue(v1)

    const wrapper = mount(MdtWorkstationTab, { props: { identity, active: true }, global: globalStubs })
    await flushPromises()

    // 自动打开的是可读版本 V1，而非失败版本 V3
    expect(vi.mocked(getMdtDraft)).toHaveBeenCalledTimes(1)
    expect(vi.mocked(getMdtDraft)).toHaveBeenCalledWith(identity, v1.material_id)

    const failedOpt = wrapper.get('select[aria-label="切换 MDT 版本"] option[value="M-FAIL"]')
    const runningOpt = wrapper.get('select[aria-label="切换 MDT 版本"] option[value="M-RUN"]')
    expect(failedOpt.text()).toContain('生成失败（不可打开）')
    expect(failedOpt.text()).not.toContain('草稿')
    expect((failedOpt.element as HTMLOptionElement).disabled).toBe(true)
    expect(runningOpt.text()).toContain('生成中')
    expect((runningOpt.element as HTMLOptionElement).disabled).toBe(true)

    // 进入起草配置页检查右侧版本列表与「返回最新草稿」按钮均不指向失败版本
    await wrapper.get('[data-testid="mdt-reconfigure-btn"]').trigger('click')
    await flushPromises()
    const backBtn = wrapper.get('[data-testid="mdt-back-latest-readable-btn"]')
    expect(backBtn.text()).toContain('V1')
    const railButtons = wrapper.findAll('.mdt-ws-ver-item')
    expect((railButtons[0].element as HTMLButtonElement).disabled).toBe(true)
    expect(railButtons[0].text()).toContain('不可打开')
    expect((railButtons[1].element as HTMLButtonElement).disabled).toBe(true)
    expect((railButtons[2].element as HTMLButtonElement).disabled).toBe(false)
    wrapper.unmount()
  })

  it('R2 P2-2：无正式 source_coverage 的旧历史稿严格按 source_table 区分病理与影像，不误报影像已获取', async () => {
    const pathOnly = makeDraft()
    pathOnly.history_only = true
    pathOnly.source_coverage = []
    pathOnly.cutoff_time = '2026-08-18T08:00:00+08:00'
    pathOnly.content_json.source_availability = { lab: 'empty', exam: 'available', drug_order: 'empty' }
    pathOnly.content_json.exams = [
      {
        fact_id: 'P1',
        exam_name: '组织病理检查',
        source_table: 'pathology_exam_report',
        report_time: '2026-08-17T10:00:00+08:00',
        conclusion: '合成腺癌结果',
      },
    ]

    const mixed = makeDraft()
    mixed.material_id = 'M-MIXED'
    mixed.version = 2
    mixed.history_only = true
    mixed.source_coverage = []
    mixed.cutoff_time = '2026-08-18T09:00:00+08:00'
    mixed.content_json.source_availability = { lab: 'empty', exam: 'available', drug_order: 'empty' }
    mixed.content_json.exams = [
      { fact_id: 'P1', exam_name: '病理检查', source_table: 'pathology_exam_report', report_time: '2026-08-17T10:00:00+08:00', conclusion: '合成病理' },
      { fact_id: 'E1', exam_name: '胸部CT', source_table: 'exam_item_report', report_time: '2026-08-17T11:00:00+08:00', conclusion: '合成影像1' },
      { fact_id: 'E2', exam_name: '超声', source_table: 'exam_item_report', report_time: '2026-08-17T12:00:00+08:00', conclusion: '合成影像2' },
    ]

    const unclassified = makeDraft()
    unclassified.material_id = 'M-UNK'
    unclassified.version = 3
    unclassified.history_only = true
    unclassified.source_coverage = []
    unclassified.cutoff_time = '2026-08-18T10:00:00+08:00'
    unclassified.content_json.source_availability = { lab: 'empty', exam: 'available', drug_order: 'empty' }
    unclassified.content_json.exams = [
      { fact_id: 'U1', exam_name: '胸部CT增强', report_time: '2026-08-17T12:00:00+08:00', conclusion: '无结构化表来源' },
    ]

    vi.mocked(prepareMdt).mockResolvedValue(samplePrepared())
    vi.mocked(listMdtVersions).mockResolvedValue({
      materials: [
        { job_id: 'J1', material_id: pathOnly.material_id, version: 1, status: 'reviewed', cutoff_time: pathOnly.cutoff_time, mode: pathOnly.mode, created_at: pathOnly.cutoff_time },
        { job_id: 'J2', material_id: mixed.material_id, version: 2, status: 'reviewed', cutoff_time: mixed.cutoff_time, mode: mixed.mode, created_at: mixed.cutoff_time },
        { job_id: 'J3', material_id: unclassified.material_id, version: 3, status: 'reviewed', cutoff_time: unclassified.cutoff_time, mode: unclassified.mode, created_at: unclassified.cutoff_time },
      ],
    })
    vi.mocked(getMdtDraft).mockImplementation(async (_ref, mid) => {
      if (mid === mixed.material_id) return mixed
      if (mid === unclassified.material_id) return unclassified
      return pathOnly
    })

    const wrapper = mount(MdtWorkstationTab, { props: { identity, active: true }, global: globalStubs })
    await flushPromises()

    // 1. 仅病理：病理已获取 1，影像为覆盖未知（绝不误标已获取）
    expect(wrapper.get('[data-testid="mdt-cov-pathology_reports"]').text()).toContain('已获取 1')
    expect(wrapper.get('[data-testid="mdt-cov-exam_reports"]').attributes('data-status')).toBe('unknown_coverage')
    expect(wrapper.get('[data-testid="mdt-cov-exam_reports"]').text()).not.toContain('已获取')

    // 2. 病理+影像混合：分别精确计数，不混计
    await wrapper.get('select[aria-label="切换 MDT 版本"]').setValue(mixed.material_id)
    await flushPromises()
    expect(wrapper.get('[data-testid="mdt-cov-pathology_reports"]').text()).toContain('已获取 1')
    expect(wrapper.get('[data-testid="mdt-cov-exam_reports"]').text()).toContain('已获取 2')

    // 3. 缺失 source_table：保守展示覆盖未知，不按项目名称关键词猜测
    await wrapper.get('select[aria-label="切换 MDT 版本"]').setValue(unclassified.material_id)
    await flushPromises()
    expect(wrapper.get('[data-testid="mdt-cov-pathology_reports"]').attributes('data-status')).toBe('unknown_coverage')
    expect(wrapper.get('[data-testid="mdt-cov-exam_reports"]').attributes('data-status')).toBe('unknown_coverage')
    wrapper.unmount()
  })

  it('R2.1 P1-2B：起草提交期间病历资料更新返回 409 mdt_source_outdated 时撤销旧确认并清理失效会诊与 AI 派生议题，保留医生手工议题且保持原取材范围', async () => {
    const draft = editableDraft()
    draft.source_outdated = false
    draft.content_json.discussion_points = [
      { text: '医生手工议题', origin: 'doctor' },
      { text: '原会诊目的', origin: 'consultation' },
      { text: '原材料AI议题', origin: 'ai', ai_original: '原材料AI议题' },
    ]
    const refreshedPrepared = samplePrepared({
      source_content_hash: 'a'.repeat(64),
      consultation_requests: [],
    })

    vi.mocked(prepareMdt)
      .mockResolvedValueOnce(samplePrepared())
      .mockResolvedValueOnce(refreshedPrepared)
    vi.mocked(listMdtVersions).mockResolvedValue({
      materials: [
        {
          job_id: 'J1',
          material_id: draft.material_id,
          version: draft.version,
          status: 'draft',
          cutoff_time: draft.cutoff_time,
          mode: draft.mode,
          created_at: draft.cutoff_time,
        },
      ],
    })
    vi.mocked(getMdtDraft).mockResolvedValue(draft)
    vi.mocked(submitMdt)
      .mockRejectedValueOnce(new MdtPrepareError('取材已变化，请核对更新后的资料。', 409, true, 'mdt_source_outdated'))
      .mockResolvedValueOnce({ job_id: 'J2', material_id: 'M-V15-2' })
    vi.mocked(getMdtJob).mockResolvedValueOnce({
      job_id: 'J2',
      material_id: 'M-V15-2',
      status: 'succeeded',
      stage: 'S7',
      percent: 100,
    })

    const wrapper = mount(MdtWorkstationTab, { props: { identity, active: true }, global: globalStubs })
    await flushPromises()

    await wrapper.get('[data-testid="mdt-reconfigure-btn"]').trigger('click')
    await flushPromises()

    await wrapper.get('[data-testid="mdt-prep-confirm-checkbox"]').setValue(true)
    await wrapper.get('[data-testid="mdt-prep-submit-btn"]').trigger('click')
    await flushPromises()

    // 1. 已触发按原取材范围的自动刷新，且刷新后必须撤销旧确认并禁用提交按钮
    expect(prepareMdt).toHaveBeenCalledTimes(2)
    expect(vi.mocked(prepareMdt).mock.calls[1][0]).toMatchObject({
      mode: draft.mode,
      cutoff_time: draft.cutoff_time,
      anchor_type: 'consultation',
      anchor_record_id: 'C1',
    })
    expect(submitMdt).toHaveBeenCalledTimes(1)
    expect((wrapper.get('[data-testid="mdt-prep-confirm-checkbox"]').element as HTMLInputElement).checked).toBe(false)
    expect((wrapper.get('[data-testid="mdt-prep-submit-btn"]').element as HTMLButtonElement).disabled).toBe(true)
    expect(wrapper.find('[data-testid="mdt-scope-stale-notice"]').exists()).toBe(true)

    // 2. 未重新勾选前直接点击提交不得发出第二次请求
    await wrapper.get('[data-testid="mdt-prep-submit-btn"]').trigger('click')
    await flushPromises()
    expect(submitMdt).toHaveBeenCalledTimes(1)

    // 3. 医生重新勾选确认后再次提交：使用最新材料哈希，仅保留医生手工议题，已清理过期会诊与 AI 派生议题
    await wrapper.get('[data-testid="mdt-prep-confirm-checkbox"]').setValue(true)
    await wrapper.get('[data-testid="mdt-prep-submit-btn"]').trigger('click')
    await flushPromises()

    expect(submitMdt).toHaveBeenCalledTimes(2)
    expect(vi.mocked(submitMdt).mock.calls[1][0]).toMatchObject({
      source_content_hash: 'a'.repeat(64),
      confirmed: true,
      discussion_points: [{ text: '医生手工议题', origin: 'doctor' }],
    })
    wrapper.unmount()
  })
})
