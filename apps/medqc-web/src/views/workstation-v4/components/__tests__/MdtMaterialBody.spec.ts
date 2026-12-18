import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import type { MdtBlock, MdtDraft } from '@/services/mdt-material-service'
import MdtMaterialBody, { mdtSections } from '../MdtMaterialBody.vue'

function block(id: string, text: string, extra: Partial<MdtBlock> = {}): MdtBlock {
  return {
    block_id: id,
    text,
    inferred: false,
    verification_status: 'verified',
    verification_issues: [],
    verification_notes: [],
    fact_ids: ['F001'],
    ...extra,
  }
}

function sample(): MdtDraft {
  const lab = {
    fact_id: 'L001',
    item_name: '肌酐',
    item_code: 'CREA',
    report_time: '2026-08-03T09:00:00+08:00',
    value: '88',
    unit: 'μmol/L',
    abnormal_indicator: 'N',
    reference_range: '44–106',
  }
  return {
    material_id: 'demo',
    version: 1,
    revision: 1,
    status: 'draft',
    source_outdated: false,
    scene: 'internal',
    mode: 'live',
    length: 'standard',
    cutoff_time: '2026-08-04T10:00:00+08:00',
    anchor: null,
    review_enabled: true,
    pending_director: false,
    first_signed_at: null,
    reviewed_at: null,
    blockers: [],
    permissions: {
      can_edit: true,
      can_review: false,
      can_archive: false,
      can_compare: false,
      can_regenerate: true,
    },
    block_actions: {
      summary: { can_delete: true, confirmable_issues: ['number_unverified'] },
      directive: { can_delete: true, confirmable_issues: [] },
    },
    stats_json: {
      pending_count: 2,
      unread_alerts: 1,
      total_blocks: 14,
      intensive_docs: 2,
      light_docs: 1,
      reference_count: 3,
    },
    content_json: {
      title: block('title', '一句话概括'),
      discussion_points: [{ text: '变化如何解释？', origin: 'ai' }],
      departments: ['肾内科'],
      summary: [
        block('summary', '概述', {
          inferred: true,
          verification_status: 'citation_unverified',
          verification_issues: ['citation_unverified', 'number_unverified'],
          verification_notes: ['引文不连续', '计量单位未核实'],
          fact_ids: ['F001', 'L002'],
        }),
      ],
      course: [block('course', '晨间查房')],
      key_findings: [block('kf', '记录值待核', { source: '病程转述' })],
      labs: [
        lab,
        {
          ...lab,
          fact_id: 'L002',
          report_time: '2026-08-03T11:30:00+08:00',
          value: '142',
          abnormal_indicator: 'H',
        },
      ],
      exams: [
        {
          fact_id: 'X001',
          exam_name: '超声',
          report_time: lab.report_time,
          conclusion: '检查结论',
        },
      ],
      data_alerts: [
        { ...block('suspect', '记录值与检验报告冲突', { alert: 'A01' }), is_error: true },
        { ...block('change', '两次报告均可核实', { alert: 'A02' }), is_error: false },
      ],
      diagnoses: [block('dx', '待排诊断')],
      treatment: [
        block('directive', '含指令的句子', {
          verification_issues: ['directive_unverified'],
          verification_status: 'directive_unverified',
          verification_notes: ['须改写或删除'],
        }),
      ],
      orders: [
        {
          fact_id: 'O001',
          prescribed_datetime: lab.report_time,
          drug_name: '示例药',
          dose: '1',
          unit: '片',
          route: '口服',
          frequency: '每日',
        },
      ],
      prior_consults: [block('consult', '落实情况不明')],
      issues: [
        {
          point_index: 1,
          conflict: block('conflict', '两份记录不一致'),
          evidence: [block('basis', '原始依据')],
          ask_departments: ['肾内科'],
        },
      ],
      extra_hints: [block('hint', '是否还需补充资料？')],
      rule_hints: [{ ...block('rule', '排除理由', { rule: 'R01' }), applicable: false }],
      dept_focus: [{ dept: '肾内科', items: [{ ...block('focus', '关注变化'), check: '肾功能' }] }],
      gaps: { qc: ['资料不足'], department_checklist: ['未能判断'] },
      warnings: ['缺少部分医嘱'],
    },
  }
}

function render() {
  const draft = sample()
  const wrapper = mount(MdtMaterialBody, {
    attachTo: document.body,
    props: {
      draft,
      readonly: false,
      busy: false,
      canEvidence: true,
    },
  })
  const buttons = (text: string) => wrapper.findAll('button').filter((b) => b.text().includes(text))
  return { draft, wrapper, buttons }
}

describe('MDT 讨论材料正文', () => {
  it('科室为空时区分清单未配置与旧稿无条目', async () => {
    const { draft, wrapper } = render()
    const groups = [
      ...draft.content_json.dept_focus,
      { dept: '肿瘤科', items: [], empty_reason: '专科核对清单未配置' },
      { dept: '其他科室', items: [] },
    ]
    await wrapper.setProps({ draft: { ...draft, content_json: { ...draft.content_json, dept_focus: groups } } })
    expect(wrapper.text()).toContain('肿瘤科 · 专科核对清单未配置')
    expect(wrapper.text()).toContain('其他科室 · 未列出专科要点')
    wrapper.unmount()
  })

  it('目录与正文同序，保留逐题来源、资料缺口和同日多次报告，不展示内部编号', async () => {
    const { wrapper, draft } = render()
    expect(mdtSections(draft).map((s) => s.id)).toEqual([
      '1',
      '2',
      '3',
      '3a',
      '4',
      '5',
      '6',
      '7',
      '7a',
      '8',
      '9',
    ])
    expect(mdtSections(draft).flatMap((s) => s.blocks)).toHaveLength(14)
    for (const text of [
      '一句话概括',
      'AI 归纳',
      '病程转述',
      '检查结论',
      '待排诊断',
      '示例药',
      '落实情况不明',
      '变化如何解释？',
      '来自补充建议',
      '肾内科',
      '两份记录不一致',
      '原始依据',
      '排除理由',
      '肾功能',
      '资料不足',
      '未能判断',
      '缺少部分医嘱',
    ]) {
      expect(wrapper.text()).toContain(text)
    }
    expect(wrapper.text()).not.toMatch(/F001|A01|R01|L002|X001|O001|b-title|unverified/)
    const table = wrapper.get('[aria-label="检验趋势"]')
    const rows = table.findAll('tbody tr')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toMatch(/09:00:00.*88/)
    expect(rows[1].text()).toMatch(/11:30:00.*142.*H/)
    expect(table.text()).toContain('44–106')
    expect(table.text()).toContain('μmol/L')
    await rows[1].get('button').trigger('click')
    expect(wrapper.emitted('evidence')).toEqual([[['L002']]])
    wrapper.unmount()
  })

  it('7a 保留时序和不明状态，程序排除项仅在审核区按需展开取证，不作为正文计数', async () => {
    const { wrapper, draft, buttons } = render()
    expect(buttons('程序排除')).toHaveLength(0)
    const last_seen = '2026-08-03T09:00:00+08:00'
    const updated: MdtDraft = {
      ...draft,
      rule_details: [
        {
          rule_id: 'R01',
          name: '常规核查',
          excluded_reason: '',
          timeline: [
            { drug: '药品甲', status: 'active', last_seen },
            { drug: '药品乙', status: 'unknown', last_seen },
          ],
        },
        {
          rule_id: 'R02',
          name: '时窗核查',
          excluded_reason: '末次记录超过观察时窗',
          timeline: [{ drug: '药品丙', status: 'stopped', last_seen }],
        },
      ],
    }
    await wrapper.setProps({ draft: updated })
    expect(wrapper.text()).toMatch(/常规核查.*药品甲.*在用.*09:00:00.*药品乙.*无法判断/s)
    expect(mdtSections(updated).find((s) => s.id === '7a')?.blocks).toEqual(
      draft.content_json.rule_hints,
    )
    expect(wrapper.text()).not.toContain('时窗核查')
    await buttons('程序排除')[0].trigger('click')
    const aside = wrapper.get('aside')
    expect(aside.text()).toMatch(/时窗核查.*末次记录超过观察时窗.*药品丙.*已停/s)
    expect(aside.text()).not.toMatch(/R02|修改此句|确认无误|stopped/)
    expect(wrapper.emitted('evidence')).toBeUndefined()
    await aside
      .findAll('button')
      .find((button) => button.text().includes('查看原文'))!
      .trigger('click')
    expect(wrapper.emitted('evidence')).toEqual([[['R02']]])
    await wrapper.setProps({ canEvidence: false })
    expect(aside.text()).not.toContain('查看原文')
    await wrapper.setProps({ draft: { ...updated, material_id: 'other' } })
    expect(wrapper.text()).not.toContain('时窗核查')
    wrapper.unmount()
  })

  it('同句保留全部问题，按服务端许可逐项确认，指令句只能进入编辑', async () => {
    const { wrapper, draft, buttons } = render()
    const summary = draft.content_json.summary[0]
    for (const note of [
      '引用待核',
      '数值待核',
      '引文不连续',
      '计量单位未核实',
      '指令性表述',
      '须改写或删除',
    ]) {
      expect(wrapper.text()).toContain(note)
    }
    expect(buttons('确认无误')).toHaveLength(1)
    await buttons('确认无误')[0].trigger('click')
    expect(wrapper.emitted('confirm')).toEqual([[summary, 'number_unverified']])
    await buttons('查看原文')[1].trigger('click')
    expect(wrapper.emitted('evidence')).toEqual([[['F001', 'L002']]])
    await buttons('修改此句')[1].trigger('click')
    expect(wrapper.emitted('edit')).toEqual([[summary]])
    expect(buttons('删除')).toHaveLength(0)
    wrapper.unmount()
  })

  it('展开已折叠章节并聚焦句子，真实变化默认收起，疑错单独已阅且不恢复证据', async () => {
    const { wrapper, draft, buttons } = render()
    const chapter = buttons('数据异常提示')[0]
    expect(wrapper.text()).not.toContain('两次报告均可核实')
    await chapter.trigger('click')
    expect(chapter.attributes('aria-expanded')).toBe('false')
    await wrapper.vm.focusSection('3a', 'change')
    expect(chapter.attributes('aria-expanded')).toBe('true')
    expect(document.activeElement?.textContent).toContain('两次报告均可核实')
    expect(buttons('标记已阅')).toHaveLength(1)
    await buttons('标记已阅')[0].trigger('click')
    expect(wrapper.emitted('acknowledge')).toEqual([['A01']])
    const updated = structuredClone(draft)
    updated.content_json.data_alerts[0].acknowledged = true
    await wrapper.setProps({ draft: updated })
    expect(buttons('标记已阅')).toHaveLength(0)
    expect(wrapper.text()).toContain('不作为证据')
    wrapper.unmount()
  })

  it('收起提示仅折叠展示且明示未解除签署校验，定位可恢复，采纳交回设置。只读禁止修改，撤销权限不展示原文入口', async () => {
    const { wrapper, draft, buttons } = render()
    await buttons('收起提示')[0].trigger('click')
    expect(wrapper.text()).not.toContain('是否还需补充资料？')
    expect(wrapper.text()).toContain('已收起的 AI 提示')
    await wrapper.vm.focusSection('7', 'hint')
    await buttons('采纳')[0].trigger('click')
    expect(wrapper.emitted('adopt')).toEqual([[draft.content_json.extra_hints[0]]])
    expect(draft.content_json.discussion_points).toHaveLength(1)
    // 含硬冲突的补充提示收起时，必须明示冲突未处理且不解除签署校验
    const blockedDraft = structuredClone(draft)
    blockedDraft.content_json.extra_hints = [
      block('hint', '含冲突的 AI 提示', {
        review_status: 'hard_conflict',
        verification_issues: ['citation_unverified'],
      }),
    ]
    await wrapper.setProps({ draft: blockedDraft })
    await buttons('收起提示')[0].trigger('click')
    expect(wrapper.text()).toContain('含冲突未处理，收起不解除签署校验')
    await wrapper.vm.focusSection('7', 'hint')
    await wrapper.setProps({ draft })
    await wrapper.setProps({ busy: true })
    expect(buttons('确认无误')[0].attributes('disabled')).toBeDefined()
    await wrapper.setProps({ readonly: true, busy: false })
    expect(buttons('查看原文').length).toBeGreaterThan(0)
    for (const action of ['确认无误', '修改此句', '标记已阅', '采纳'])
      expect(buttons(action)).toHaveLength(0)
    await wrapper.setProps({ canEvidence: false })
    expect(buttons('查看原文')).toHaveLength(0)
    wrapper.unmount()
  })

  it('客观事实去掉常态绿色角标，常规AI归纳改为章节级审阅提醒，保留冲突/失效/已审定及按节确认', async () => {
    const draft = sample()
    draft.content_json.title = block('title', '结构化标题', {
      provenance: 'structured',
      origin_provenance: 'structured',
      review_status: 'data_consistent',
    })
    draft.content_json.summary = [
      block('s1', 'AI 归纳待审阅句子', {
        inferred: true,
        provenance: 'ai_summary',
        origin_provenance: 'ai_summary',
        review_status: 'pending_review',
        verification_status: 'wording_unverified',
        verification_issues: ['wording_unverified'],
        verification_notes: ['AI 归纳内容，请医生核对原引文后审阅确认'],
      }),
    ]
    draft.content_json.course = [
      block('c1', '完整原文摘录句', {
        provenance: 'excerpt',
        origin_provenance: 'excerpt',
        review_status: 'data_consistent',
      }),
    ]
    draft.content_json.diagnoses = [
      block('dx1', '医生修订后的诊断', {
        provenance: 'doctor',
        origin_provenance: 'ai_summary',
        review_status: 'approved',
        verification_status: 'edited_by_doctor',
      }),
    ]
    draft.content_json.treatment = [
      block('t1', '明确冲突句', {
        provenance: 'ai_summary',
        origin_provenance: 'ai_summary',
        review_status: 'hard_conflict',
        verification_status: 'citation_unverified',
        verification_issues: ['citation_unverified'],
      }),
    ]
    draft.content_json.prior_consults = [
      block('pc1', '证据失效句', {
        provenance: 'ai_summary',
        origin_provenance: 'ai_summary',
        review_status: 'evidence_stale',
        verification_status: 'citation_unverified',
        verification_issues: ['citation_unverified'],
      }),
      block('pc2', '既往会诊建议暂停手术', {
        provenance: 'ai_summary',
        origin_provenance: 'ai_summary',
        review_status: 'pending_review',
        verification_status: 'wording_unverified',
        verification_issues: ['wording_unverified'],
        verification_notes: ['含既有会诊/检查报告原文建议，已核实出自原记录，请医生核对确认'],
      }),
    ]
    draft.section_actions = {
      '1': { can_confirm: true, pending_block_ids: ['s1'], blocked_reason: '' },
      '5': { can_confirm: false, pending_block_ids: [], blocked_reason: '存在明确冲突' },
    }
    draft.critic_hints = []
    const wrapper = mount(MdtMaterialBody, {
      attachTo: document.body,
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    for (const label of [
      '原始数据',
      '病历摘录',
      'AI 归纳',
      '医生编辑',
      '明确冲突',
      '医生已审定',
      '证据失效',
    ]) {
      expect(wrapper.text()).toContain(label)
    }
    // 客观事实（data_consistent）不再显示常态绿色“数据一致”角标，但保留容器语义属性与原文查看入口
    expect(wrapper.find('[data-block-id="title"] .review-status-tag').exists()).toBe(false)
    expect(wrapper.find('[data-block-id="c1"] .review-status-tag').exists()).toBe(false)
    expect(wrapper.get('[data-block-id="title"]').attributes('data-review-status')).toBe('data_consistent')
    expect(wrapper.get('[data-block-id="c1"]').attributes('data-review-status')).toBe('data_consistent')
    // 常规 AI 归纳句子收起句级黄色角标与重复理由框，由章节级提醒 + 按节确认承载
    expect(wrapper.find('[data-block-id="s1"] .review-status-tag').exists()).toBe(false)
    expect(wrapper.find('[data-block-id="s1"] .reasons').exists()).toBe(false)
    expect(wrapper.get('[data-testid="mdt-section-ai-cue"][data-section="1"]').text()).toContain(
      'AI 归纳 · 待审阅 1 句',
    )
    expect(wrapper.get('[data-testid="mdt-section-blocker"][data-section="5"]').text()).toContain(
      '存在明确冲突',
    )
    // 含专项提示（既往会诊原文建议）的待审句仍保留句级说明
    expect(wrapper.find('[data-block-id="pc2"] .reasons').exists()).toBe(true)
    expect(wrapper.get('[data-block-id="pc2"]').text()).toContain('含既有会诊/检查报告原文建议')
    expect(wrapper.findAll('[data-testid="mdt-critic-hint"]')).toHaveLength(0)
    const sectionBtns = wrapper.findAll('[data-testid="mdt-section-confirm"]')
    expect(sectionBtns).toHaveLength(1)
    expect(sectionBtns[0].attributes('data-section')).toBe('1')
    expect(sectionBtns[0].text()).toContain('审阅确认本节（1）')
    await sectionBtns[0].trigger('click')
    expect(wrapper.emitted('confirm-section')).toEqual([['1']])

    // 仅 assist 模式显式透出非阻断提示（白名单枚举中文映射）；只读模式隐藏按节确认按钮。
    await wrapper.setProps({
      draft: {
        ...draft,
        critic_hints: [
          {
            block_id: 's1',
            section: 'summary',
            verdict: 'issue',
            issue_types: ['semantic_conflict', 'time_mismatch'],
            reason_code: 'ok',
          },
        ],
      },
      readonly: true,
    })
    expect(wrapper.findAll('[data-testid="mdt-section-confirm"]')).toHaveLength(0)
    expect(wrapper.get('[data-testid="mdt-critic-hint"]').text()).toContain(
      '辅助审校提示（仅供参考）：语义可能冲突、时间归属待核',
    )
    wrapper.unmount()
  })

  it('R7：折叠章节须先展开再确认，第七节按题、第八节按科室独立确认', async () => {
    const draft = sample()
    draft.content_json.discussion_points = [
      { text: '问题一如何处理？', origin: 'doctor' },
      { text: '问题二如何处理？', origin: 'doctor' },
    ]
    draft.content_json.issues = [
      {
        point_index: 1,
        conflict: block('q1', '题一待审', { verification_issues: ['wording_unverified'] }),
        evidence: [],
        ask_departments: ['心内科'],
      },
      {
        point_index: 2,
        conflict: block('q2', '题二待审', { verification_issues: ['wording_unverified'] }),
        evidence: [],
        ask_departments: ['肾内科'],
      },
    ]
    draft.content_json.dept_focus = [
      { dept: '心内科', items: [{ ...block('d1', '心内科待审', { verification_issues: ['wording_unverified'] }), check: '心电图' }] },
      { dept: '肾内科', items: [{ ...block('d2', '肾内科待审', { verification_issues: ['wording_unverified'] }), check: '肾功能' }] },
    ]
    draft.section_actions = {
      '1': { can_confirm: true, pending_block_ids: ['summary'], blocked_reason: '' },
      '7:issue:1': { can_confirm: true, pending_block_ids: ['q1'], blocked_reason: '' },
      '7:issue:2': { can_confirm: true, pending_block_ids: ['q2'], blocked_reason: '' },
      '8:dept:心内科': { can_confirm: true, pending_block_ids: ['d1'], blocked_reason: '' },
      '8:dept:肾内科': { can_confirm: true, pending_block_ids: ['d2'], blocked_reason: '' },
    }
    const wrapper = mount(MdtMaterialBody, {
      attachTo: document.body,
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    // 1) 折叠第 1 节后不得直接确认，应切换为“展开并审阅”。
    await wrapper.findAll('.chapter-toggle')[0].trigger('click')
    expect(wrapper.find('[data-testid="mdt-section-confirm"][data-section="1"]').exists()).toBe(false)
    const unfoldBtn = wrapper.get('[data-testid="mdt-section-unfold"][data-section="1"]')
    await unfoldBtn.trigger('click')
    expect(wrapper.emitted('confirm-section')).toBeUndefined()
    expect(wrapper.find('[data-testid="mdt-section-confirm"][data-section="1"]').exists()).toBe(true)

    // 2) 第七节双题与第八节双科各自独立触发确认范围。
    await wrapper.get('[data-testid="mdt-section-confirm"][data-section="7:issue:1"]').trigger('click')
    await wrapper.get('[data-testid="mdt-section-confirm"][data-section="8:dept:心内科"]').trigger('click')
    expect(wrapper.emitted('confirm-section')).toEqual([['7:issue:1'], ['8:dept:心内科']])
    wrapper.unmount()
  })

  it('检查报告采用卡片展示，检验趋势合并为五列，且正文按风险分级且不重复渲染辅助提示', () => {
    const draft = sample()
    draft.content_json.summary = [
      block('routine1', '常规归纳句', {
        inferred: true,
        review_status: 'pending_review',
        verification_status: 'wording_unverified',
        verification_issues: ['wording_unverified'],
        verification_notes: ['AI 归纳内容，请医生核对原引文后审阅确认'],
      }),
      block('warn1', '数值待核句', {
        review_status: 'evidence_stale',
        verification_status: 'number_unverified',
        verification_issues: ['number_unverified'],
        verification_notes: ['数值待核实'],
      }),
      block('hard1', '明确冲突句', {
        review_status: 'hard_conflict',
        verification_status: 'directive_unverified',
        verification_issues: ['directive_unverified'],
        verification_notes: ['须改写或删除'],
      }),
    ]
    draft.critic_hints = [
      {
        block_id: 'routine1',
        section: 'summary',
        verdict: 'issue',
        issue_types: ['semantic_conflict'],
        reason_code: 'ok',
      },
    ]
    const wrapper = mount(MdtMaterialBody, {
      attachTo: document.body,
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    // 检查报告以卡片展示，不挤压在窄表格中
    const examRegion = wrapper.get('[aria-label="检查报告"]')
    expect(examRegion.findAll('.exam-card')).toHaveLength(1)
    expect(examRegion.find('table').exists()).toBe(false)
    expect(examRegion.text()).toContain('超声')
    expect(examRegion.text()).toContain('检查结论')

    // 检验趋势五列展示（含来源列），结果列合并数值、单位与异常箭头
    const labHeaders = wrapper
      .get('[aria-label="检验趋势"]')
      .findAll('thead th')
      .map((th) => th.text())
    expect(labHeaders).toEqual(['检验项目', '报告时间', '结果', '参考范围', '来源'])
    expect(wrapper.get('[aria-label="检验趋势"]').text()).toContain('↑ H')

    // 视觉三层分级：常规待审不挂高警报 has-warning，数值待核为 warning，明确冲突为 danger
    const routineEl = wrapper.get('[data-block-id="routine1"]')
    const warnEl = wrapper.get('[data-block-id="warn1"]')
    const hardEl = wrapper.get('[data-block-id="hard1"]')
    expect(routineEl.classes()).toContain('sentence--pending')
    expect(routineEl.classes()).not.toContain('has-warning')
    expect(warnEl.classes()).toContain('sentence--warning')
    expect(hardEl.classes()).toContain('sentence--danger')

    // 辅助审校提示每块仅渲染一次
    expect(routineEl.findAll('[data-testid="mdt-critic-hint"]')).toHaveLength(1)
    wrapper.unmount()
  })

  it('检验趋势兼容超长项目名、长单位、长参考范围、定性结果与缺参考范围，并暴露章节容器供滚动联动', () => {
    const draft = sample()
    draft.content_json.labs = [
      {
        fact_id: 'L101',
        item_name: '抗双链DNA抗体定量测定（化学发光微粒子免疫法）',
        item_code: 'DSDNA',
        report_time: '2026-08-03T09:00:00+08:00',
        value: '268.5',
        unit: 'kIU/mL(参考法)',
        abnormal_indicator: 'H',
        reference_range: '阴性 <100；临界 100–120；阳性 >120',
      },
      {
        fact_id: 'L102',
        item_name: '抗核抗体核型（间接免疫荧光）',
        item_code: 'ANA',
        report_time: '2026-08-03T09:05:00+08:00',
        value: '阳性（核均质型 1:320）',
        unit: '',
        abnormal_indicator: '',
        reference_range: '',
      },
    ]
    const wrapper = mount(MdtMaterialBody, {
      attachTo: document.body,
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    const rows = wrapper.get('[aria-label="检验趋势"]').findAll('tbody tr')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain('抗双链DNA抗体定量测定（化学发光微粒子免疫法）')
    expect(rows[0].text()).toContain('268.5')
    expect(rows[0].text()).toContain('↑ H')
    expect(rows[1].text()).toContain('阳性（核均质型 1:320）')
    expect(rows[1].get('.col-ref').text()).toBe('—')
    expect(wrapper.vm.getChapterElements().length).toBe(11)
    wrapper.unmount()
  })

  it('混合红黄灯章节与专项待审章节必须展示服务端阻断提示，不得被待审计数掩盖', () => {
    const draft = sample()
    draft.content_json.treatment = [
      block('red', '明确冲突句', {
        provenance: 'ai_summary',
        review_status: 'hard_conflict',
        verification_status: 'citation_unverified',
        verification_issues: ['citation_unverified'],
      }),
      block('yellow', '归纳句', {
        provenance: 'ai_summary',
        review_status: 'pending_review',
        verification_status: 'wording_unverified',
        verification_issues: ['wording_unverified'],
      }),
    ]
    draft.section_actions = {
      '5': {
        can_confirm: false,
        pending_block_ids: ['red', 'yellow'],
        blocked_reason: '本节含明确冲突、证据失效或指令表述，不可按节确认，请逐条修改或删除。',
      },
    }
    const wrapper = mount(MdtMaterialBody, {
      attachTo: document.body,
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    expect(wrapper.find('[data-testid="mdt-section-confirm"][data-section="5"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="mdt-section-blocker"][data-section="5"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="mdt-section-blocker"][data-section="5"]').text()).toContain(
      '不可按节确认',
    )
    wrapper.unmount()
  })

  it.each([
    '检验行未标明标本前缀，请核对对应标本的阴阳性结果',
    '并列停用项目措辞与原文略有差异，请对照原文核实',
    '用药状态为自然语言归纳，请对照原文核实',
    '含 AI 归纳的数值区间，程序无法核实是否遗漏范围外测值，请对照原文逐条核实',
    '含用药或诊疗状态归纳，请对照原文逐条核实',
    '含否定或阴阳性表述改写，请逐句对照原文核实',
  ])('专项复核提醒 %s 不得按普通黄灯折叠，必须在句级完整展示', (note) => {
    const draft = sample()
    draft.content_json.treatment = [
      block('target', '需要核实的用药或检验事实', {
        provenance: 'ai_summary',
        review_status: 'pending_review',
        verification_status: 'wording_unverified',
        verification_issues: ['wording_unverified'],
        verification_notes: [note],
      }),
    ]
    draft.section_actions = {
      '5': {
        can_confirm: false,
        pending_block_ids: ['target'],
        blocked_reason: '本节含专项核实提醒，请先逐条对照原文单独确认或改写，不可混入批量确认。',
      },
    }
    const wrapper = mount(MdtMaterialBody, {
      attachTo: document.body,
      props: { draft, readonly: false, busy: false, canEvidence: true },
    })
    expect(wrapper.get('[data-block-id="target"]').text()).toContain(note)
    expect(wrapper.find('[data-testid="mdt-section-blocker"][data-section="5"]').text()).toContain(
      '专项核实提醒',
    )
    wrapper.unmount()
  })
})
