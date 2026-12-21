import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import MdtMaterialBody, { mdtSections } from '../MdtMaterialBody.vue'
import type { MdtBlock, MdtDraft } from '@/services/mdt-material-service'

function block(id: string, text: string, patch: Partial<MdtBlock> = {}): MdtBlock {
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

function sampleDraft(): MdtDraft {
  return {
    material_id: 'MDT-V3-1',
    version: 1,
    revision: 1,
    status: 'draft',
    mode: 'post_discharge',
    scene: 'internal',
    length: 'standard',
    cutoff_time: '2026-08-06T14:00:00+08:00',
    anchor: null,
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
      can_compare: false,
      can_regenerate: true,
      can_export: false,
    },
    blockers: [],
    block_actions: { 'b-s-1': { can_delete: true } },
    stats_json: {
      total_blocks: 5,
      pending_count: 0,
      unread_alerts: 0,
      intensive_docs: 4,
      light_docs: 2,
      reference_count: 6,
    },
    content_json: {
      schema_version: 'mdt-v3',
      patient_info: {
        department: '呼吸内科',
        sex: '女',
        age: '70岁',
        admission_time: '2026-08-01T08:00:00+08:00',
        discharge_time: '2026-08-06T12:00:00+08:00',
        hospital_days: 6,
      },
      title: block('b-title-1', '右肺结节合并泌尿系感染'),
      discussion_points: [{ text: '是否调整抗感染方案？', origin: 'doctor' }],
      departments: ['呼吸内科', '感染科'],
      summary: [block('b-s-1', '患者因发热咳嗽入院，伴泌尿系粪肠球菌感染。', { inferred: true })],
      course: [block('b-c-1', '2026-08-02 尿培养示粪肠球菌；2026-08-04 胸部CT示右肺上叶结节。')],
      raw_diagnoses: [
        {
          diagnosis_name: '右肺上叶结节',
          diagnosis_type: '入院诊断',
          diagnosis_source: '入院记录',
          diagnosis_code: 'R91.1',
          is_main: true,
        },
      ],
      diagnoses: [],
      key_findings: [block('b-kf-1', '2026-08-02 细菌结果[尿液] 粪肠球菌', { fact_ids: ['L01'] })],
      treatment: [block('b-tx-1', '予抗感染治疗。')],
      prior_consults: [],
      raw_consultations: [
        {
          document_id: 'C1',
          department: '感染科',
          time: '2026-08-03T15:00:00+08:00',
          status: 'official_opinion',
          has_official_opinion: true,
          opinion: '根据尿培养药敏继续当前方案并复查尿常规。',
          excerpt: '根据尿培养药敏继续当前方案并复查尿常规。',
          fact_ids: ['F02'],
        },
        {
          document_id: 'C2',
          department: '胸外科',
          time: '2026-08-04T10:00:00+08:00',
          status: 'request_only',
          has_official_opinion: false,
          opinion: '',
          excerpt: '请胸外科会诊协助评估右肺结节。',
          fact_ids: [],
        },
      ],
      surgeries: [],
      labs: [
        {
          fact_id: 'L01',
          item_code: 'AD015',
          item_name: '细菌结果（质谱法）1：',
          specimen: '尿液',
          report_time: '2026-08-02T09:00:00+08:00',
          value: '粪肠球菌',
          unit: '',
          abnormal_indicator: '阳性',
          reference_range: '',
        },
        {
          fact_id: 'L02',
          item_code: 'AD015',
          item_name: '细菌结果（质谱法）1：',
          specimen: '痰',
          report_time: '2026-08-03T09:00:00+08:00',
          value: '流感嗜血杆菌',
          unit: '',
          abnormal_indicator: '阳性',
          reference_range: '',
        },
        {
          fact_id: 'L03',
          item_code: 'CREA',
          item_name: '肌酐',
          specimen: '',
          report_time: '2026-08-03T10:00:00+08:00',
          value: '62',
          unit: 'μmol/L',
          abnormal_indicator: 'N',
          reference_range: '41-81',
        },
      ],
      exams: [
        {
          fact_id: 'X01',
          exam_name: '胸部CT平扫',
          source_table: 'exam_item_report',
          report_time: '2026-08-04T11:00:00+08:00',
          conclusion: '右肺上叶结节，建议随访。',
        },
      ],
      orders: [
        {
          fact_id: 'O01',
          prescribed_datetime: '2026-08-02T10:00:00+08:00',
          drug_name: '氨氯地平片',
          dose: '5',
          unit: 'mg',
          frequency: 'qd',
          route: '口服',
        },
      ],
      stopped_orders: [
        {
          fact_id: 'SO01',
          drug_name: '头孢曲松',
          prescribed_datetime: '2026-08-01T12:00:00+08:00',
          stopped_at: '2026-08-03T08:00:00+08:00',
        },
      ],
      issues: [
        {
          point_index: 1,
          conflict: block('b-is-1-conflict', '需结合尿培养与胸部CT综合评估感染控制时机', { inferred: true }),
          evidence: [block('b-is-1-1', '2026-08-02 尿培养示粪肠球菌', { fact_ids: ['L01'] })],
          ask_departments: ['感染科'],
        },
      ],
      extra_hints: [block('b-eh-1', '建议同步关注肾功能变化', { inferred: true })],
      data_alerts: [],
      rule_hints: [],
      dept_focus: [{ dept: '感染科', items: [block('b-df-1-1', '尿液培养粪肠球菌', { fact_ids: ['L01'] }) as MdtBlock & { check: string }] }],
      mdt_opinion: block('b-opinion-1', '', { fact_ids: [], provenance: 'doctor' }),
      source_availability: { lab: 'available', exam: 'available', drug_order: 'available' },
      missing_tables: [],
      gaps: { qc: [], department_checklist: [] },
      warnings: [],
    },
  }
}

describe('MDT 讨论材料正文（MDT-SIMPLIFY-03 六部分结构）', () => {
  it('按新版六部分展示，彻底移除红黄绿灯、逐句确认、逐节确认与 Critic 提示', () => {
    const draft = sampleDraft()
    expect(mdtSections(draft).map((s) => s.id)).toEqual(['1', '2', '3', '4', '5', '6'])
    const wrapper = mount(MdtMaterialBody, {
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    const text = wrapper.text()
    expect(text).toContain('患者基本情况')
    expect(text).toContain('右肺上叶结节')
    expect(text).toContain('AI 病情摘要')
    expect(text).toContain('AI 诊疗经过')
    expect(text).toContain('当前主要问题及 MDT 讨论重点')
    expect(text).toContain('原始临床资料')
    expect(text).toContain('MDT 讨论意见')

    // 彻底无红黄绿灯、逐句确认、逐节确认、Critic、忽略/收起提示
    expect(wrapper.find('[data-testid="mdt-section-confirm"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="mdt-section-blocker"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="mdt-section-ai-cue"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="mdt-critic-hint"]').exists()).toBe(false)
    expect(text).not.toMatch(/确认无误|审阅确认本节|引用待核|数值待核|措辞待核|指令性表述|收起提示/)
  })

  it('原始检验默认折叠，展开后展示标本列（含未注明）并在 471 行长病历下分页挂载', async () => {
    const draft = sampleDraft()
    // 构造 Case-4 同规模 471 行原始检验，验证不截断但默认折叠、展开后分页只挂 30 行 DOM。
    draft.content_json.labs = Array.from({ length: 471 }, (_, idx) => ({
      fact_id: `L${idx + 1}`,
      item_code: `CODE-${idx + 1}`,
      item_name: idx === 0 ? '细菌结果（质谱法）1：' : `检验项目${idx + 1}`,
      specimen: idx === 0 ? '尿液' : idx === 1 ? '痰' : idx === 2 ? '' : '血清',
      report_time: '2026-08-03T10:00:00+08:00',
      value: idx % 10 === 0 ? '120' : '50',
      unit: 'U/L',
      abnormal_indicator: idx % 10 === 0 ? 'H' : 'N',
      reference_range: '0-80',
    }))
    const wrapper = mount(MdtMaterialBody, {
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    // 首屏检验表默认折叠，0 行 <tr> 挂入 DOM
    expect(wrapper.find('.lab-table').exists()).toBe(false)
    expect(wrapper.get('[data-testid="mdt-raw-labs"]').text()).toContain('共 471 条')

    // 点击展开后仅挂载第 1 页 30 行 DOM，并完整保留 16 页可翻阅
    await wrapper.get('[data-testid="mdt-raw-labs"] .raw-group-toggle').trigger('click')
    expect(wrapper.findAll('.lab-table tbody tr')).toHaveLength(30)
    const tableText = wrapper.get('.lab-table').text()
    expect(tableText).toContain('尿液')
    expect(tableText).toContain('痰')
    expect(tableText).toContain('未注明')
    expect(wrapper.get('[data-testid="mdt-raw-labs"]').text()).toContain('第 1 / 16 页')

    // 切换仅异常筛选
    await wrapper.findAll('.lab-filter-btn')[1].trigger('click')
    expect(wrapper.get('[data-testid="mdt-raw-labs"]').text()).toContain('48 条')
  })

  it('原始会诊区分正式会诊意见与会诊申请，且第六部分 MDT 讨论意见支持保存与只读锁定', async () => {
    const draft = sampleDraft()
    const wrapper = mount(MdtMaterialBody, {
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    await wrapper.get('[data-testid="mdt-raw-consults"] .raw-group-toggle').trigger('click')
    const consultText = wrapper.get('[data-testid="mdt-raw-consults"]').text()
    expect(consultText).toContain('正式会诊意见')
    expect(consultText).toContain('会诊申请（未见正式回复）')

    const textarea = wrapper.get('[data-testid="mdt-opinion-input"]')
    await textarea.setValue('多学科讨论建议先完成 7 天抗感染疗程后复查 CT。')
    await wrapper.get('[data-testid="mdt-opinion-save"]').trigger('click')
    expect(wrapper.emitted('save-opinion')).toEqual([['多学科讨论建议先完成 7 天抗感染疗程后复查 CT。']])

    // 签署只读状态下锁定讨论意见且隐藏修改按钮
    await wrapper.setProps({ readonly: true })
    expect(wrapper.find('[data-testid="mdt-opinion-input"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="mdt-opinion-readonly"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('修改此句')
  })

  it('检验异常统计严格依据结构化 abnormal_indicator，绝不按结果自由文本正则推断，且保留原始值与冲突标本提示', async () => {
    const draft = sampleDraft()
    draft.content_json.labs = [
      { fact_id: 'L1', item_code: 'C1', item_name: '核酸', specimen: '咽拭子', report_time: '2026-08-02T10:00:00+08:00', value: '未检出', unit: '', abnormal_indicator: 'N', reference_range: '阴性' },
      { fact_id: 'L2', item_code: 'C2', item_name: '涂片', specimen: '痰', report_time: '2026-08-02T10:00:00+08:00', value: '未见异常', unit: '', abnormal_indicator: 'N', reference_range: '正常' },
      { fact_id: 'L3', item_code: 'C3', item_name: '白细胞', specimen: '全血', report_time: '2026-08-02T10:00:00+08:00', value: '15.2', unit: '×10^9/L', abnormal_indicator: 'H', reference_range: '3.5-9.5' },
      { fact_id: 'L4', item_code: 'C4', item_name: '血钾', specimen: '血清', report_time: '2026-08-02T10:00:00+08:00', value: '2.8', unit: 'mmol/L', abnormal_indicator: 'LL', reference_range: '3.5-5.3' },
      { fact_id: 'L5', item_code: 'C5', item_name: '抗原', specimen: '', specimen_status: 'conflict', report_time: '2026-08-02T10:00:00+08:00', value: '阳性(+)', unit: '', abnormal_indicator: '', reference_range: '阴性' },
      { fact_id: 'L6', item_code: 'C6', item_name: '未知标志项', specimen: '血清', report_time: '2026-08-02T10:00:00+08:00', value: '异常检出', unit: '', abnormal_indicator: 'UNK', reference_range: '' },
      { fact_id: 'L7', item_code: 'C7', item_name: '标志与文本不一致甲', specimen: '血清', report_time: '2026-08-02T10:00:00+08:00', value: '阳性', unit: '', abnormal_indicator: 'N', reference_range: '' },
      { fact_id: 'L8', item_code: 'C8', item_name: '标志与文本不一致乙', specimen: '血清', report_time: '2026-08-02T10:00:00+08:00', value: '未见异常', unit: '', abnormal_indicator: '↑', reference_range: '' },
    ]
    const wrapper = mount(MdtMaterialBody, {
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    // 只有 L3(H)、L4(LL)、L8(↑) 3 条结构化异常标志被计入异常；L1/L2/L5(空标志)/L6(未知)/L7(N) 均不被文本正则误判
    expect(wrapper.get('[data-testid="mdt-raw-labs"]').text()).toContain('共 8 条（异常 3 条）')
    await wrapper.get('[data-testid="mdt-raw-labs"] .raw-group-toggle').trigger('click')
    const tableText = wrapper.get('.lab-table').text()
    expect(tableText).toContain('阳性(+)')
    expect(tableText).toContain('来源冲突（待核）')
    await wrapper.findAll('.lab-filter-btn')[1].trigger('click')
    expect(wrapper.findAll('.lab-table tbody tr')).toHaveLength(3)
  })

  it('手术记录截断摘要提供查看完整原文入口，且原始资料表格保持严格只读', async () => {
    const draft = sampleDraft()
    draft.content_json.surgeries = [
      {
        document_id: 'SURG-1',
        doc_ref: 'D01',
        title: '手术记录',
        time: '2026-08-03T15:00:00+08:00',
        excerpt: '术中所见摘要…',
        truncated: true,
        fact_ids: [],
      },
    ]
    const wrapper = mount(MdtMaterialBody, {
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    await wrapper.get('[data-testid="mdt-raw-surgeries"] .raw-group-toggle').trigger('click')
    const surgBox = wrapper.get('[data-testid="mdt-raw-surgeries"]')
    expect(surgBox.text()).toContain('查看完整原文')
    expect(surgBox.text()).not.toContain('修改此句')
    const fullBtn = surgBox.findAll('button').find((b) => b.text().includes('查看完整原文'))
    await fullBtn!.trigger('click')
    expect(wrapper.emitted('evidence')).toEqual([[['D01']]])
    // 第五部分原始资料整体不包含 AI 修改入口
    expect(wrapper.get('[data-testid="mdt-raw-clinical-section"]').text()).not.toContain('修改此句')
  })

  it('R3 P1：主从标本冲突（即使明细含原标本名）统一展示“来源冲突（待核）”，不静默归为单一标本', async () => {
    const draft = sampleDraft()
    draft.content_json.labs = [
      {
        fact_id: 'L1',
        item_code: 'C1',
        item_name: '培养',
        specimen: '尿液',
        specimen_status: 'conflict',
        report_time: '2026-08-02T10:00:00+08:00',
        value: '合成菌',
        unit: '',
        abnormal_indicator: 'H',
        reference_range: '',
      },
      {
        fact_id: 'L2',
        item_code: 'C2',
        item_name: '尿常规白细胞',
        specimen: '尿液',
        report_time: '2026-08-02T10:00:00+08:00',
        value: '3+',
        unit: '',
        abnormal_indicator: 'H',
        reference_range: '',
      },
    ]
    const wrapper = mount(MdtMaterialBody, {
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    await wrapper.get('[data-testid="mdt-raw-labs"] .raw-group-toggle').trigger('click')
    const rows = wrapper.findAll('.lab-table tbody tr')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('来源冲突（待核）')
    expect(rows[0].text()).not.toContain('尿液')
    expect(rows[1].text()).toContain('尿液')
  })
})
