import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

enableAutoUnmount(afterEach)

import {
  resetRemediationCopySettingForTests,
  setRemediationCopySettingStateForTests,
} from '@/composables/useRemediationCopySetting'
import {
  getLuxian0609RemediationCopySettings,
  requestLuxian0609RemediationCopy,
  updateLuxian0609RemediationCopySettings,
  type Luxian0609RemediationCopyPayload,
} from '@/services/luxian-remediation-copy-service'
import { requestLuxian0609RemediationDraft } from '@/services/sichuan-rule-workspace-service'
import QcRemediationCopyPanel from '../QcRemediationCopyPanel.vue'
import QcRemediationCopyToggle from '../QcRemediationCopyToggle.vue'
import QcRemediationSuggestion from '../QcRemediationSuggestion.vue'
import {
  DEFAULT_CLIPBOARD_NOTICE,
  GROUP_A_RULE_IDS,
  GROUP_B_RULE_IDS,
  GROUP_C_RULE_IDS,
  GROUP_D_RULE_IDS,
  isRemediationCopyRule,
  LX0609_REMEDIATION_COPY_RULE_IDS,
} from '../remediationCopyModel'

vi.mock('@/services/luxian-remediation-copy-service', () => ({
  getLuxian0609RemediationCopySettings: vi.fn(),
  updateLuxian0609RemediationCopySettings: vi.fn(),
  requestLuxian0609RemediationCopy: vi.fn(),
}))

vi.mock('@/services/sichuan-rule-workspace-service', () => ({
  requestLuxian0609RemediationDraft: vi.fn(),
}))

const RECORD_CONTEXT = {
  instituteId: 'LX-HOSP',
  patientId: 'P-1001',
  visitId: 'V-2001',
  jobId: 'job-001',
  recordRef: 'rec_001',
}

const BASE_SUGGESTION = [
  '修改对象：出院记录',
  '需要补充：出院带药明细',
  '推荐写法：请按处方核对并补全出院带药用法用量。',
  '注意事项：仅依据核实后的处方与诊疗记录书写，不得编造。',
].join('\n')

function buildPayload(
  overrides: Partial<Luxian0609RemediationCopyPayload> = {},
): Luxian0609RemediationCopyPayload {
  return {
    schema_version: 'lx0609-remediation-copy-v1',
    enabled: true,
    available: true,
    reason: '',
    rule_id: 'LX0609-08-01-02',
    rule_group: 'A',
    status: 'non_compliant',
    reason_code: 'required_field_missing',
    mode: 'copy_supplement',
    can_copy: true,
    copy_button_label: '复制补写文字',
    copy_blocked_reason: '',
    target_location: '出院记录出院带药明细',
    guidance: '请按处方补全缺失的带药名称、剂量、频次与疗程。',
    guidance_action_label: '查看依据',
    evidence_links: [
      {
        source_ref: 'src_000000000000000000000001',
        source_type: 'discharge_record',
        source_label: '出院记录',
        record_time: '2026-08-10 09:00',
        field_path: '出院带药',
        excerpt: '出院带药：阿司匹林肠溶片。',
      },
    ],
    verified_facts: [],
    candidates: [],
    selection_mode: 'none',
    comparison_rows: [],
    confirm_fields: [],
    copy_template: {
      kind: 'static',
      base_text: '出院带药：阿司匹林肠溶片 100mg 口服 每日1次。',
    },
    data_gap_guidance: null,
    warnings: [],
    snippet_only_notice: '',
    clipboard_notice: DEFAULT_CLIPBOARD_NOTICE,
    material_source: 'frozen_job_snapshot',
    job_id: 'job-001',
    ...overrides,
  }
}

describe('LX0609 55-rule registry completeness', () => {
  it('contains exact 6+12+6+31=55 unique enabled rules, includes the 7 restored rules, and excludes paused death rules, 03-01-02/03, and acceptance-only rules', () => {
    expect(GROUP_A_RULE_IDS).toHaveLength(6)
    expect(GROUP_B_RULE_IDS).toHaveLength(12)
    expect(GROUP_C_RULE_IDS).toHaveLength(6)
    expect(GROUP_D_RULE_IDS).toHaveLength(31)
    expect(LX0609_REMEDIATION_COPY_RULE_IDS).toHaveLength(55)
    expect(new Set(LX0609_REMEDIATION_COPY_RULE_IDS).size).toBe(55)

    expect(isRemediationCopyRule('LX0609-04-02-06')).toBe(false)
    expect(isRemediationCopyRule('LX0609-04-02-08')).toBe(false)
    expect(isRemediationCopyRule('LX0609-04-02-09')).toBe(false)
    expect(isRemediationCopyRule('LX0609-09-02-01')).toBe(false)
    expect(isRemediationCopyRule('LX0609-03-01-01')).toBe(true)
    expect(isRemediationCopyRule('LX0609-03-01-04')).toBe(true)
    expect(isRemediationCopyRule('LX0609-04-01-03')).toBe(true)
    expect(isRemediationCopyRule('LX0609-04-01-04')).toBe(true)
    expect(isRemediationCopyRule('LX0609-04-01-05')).toBe(true)
    expect(isRemediationCopyRule('LX0609-04-05-01')).toBe(true)
    expect(isRemediationCopyRule('LX0609-04-05-02')).toBe(true)
    expect(isRemediationCopyRule('LX0609-03-01-02')).toBe(false)
    expect(isRemediationCopyRule('LX0609-03-01-03')).toBe(false)
    expect(isRemediationCopyRule('LX0609-04-02-07')).toBe(false)
    expect(isRemediationCopyRule('LX0609-04-01-02')).toBe(false)
    expect(isRemediationCopyRule('LX0609-04-03-01')).toBe(false)
    expect(isRemediationCopyRule('LX0609-04-04-03')).toBe(true)
    expect(isRemediationCopyRule('04-04-03')).toBe(true)
    expect(isRemediationCopyRule('LX0609-08-01-05')).toBe(true)
    expect(isRemediationCopyRule('LX0609-08-01-02')).toBe(true)
    expect(isRemediationCopyRule('08-01-02')).toBe(true)
  })
})

describe('QcRemediationCopyPanel & QcRemediationSuggestion integration', () => {
  const writeTextMock = vi.fn()

  beforeEach(() => {
    vi.resetAllMocks()
    resetRemediationCopySettingForTests()
    setRemediationCopySettingStateForTests({
      enabled: true,
      canManage: true,
      loaded: true,
      revision: 1,
      source: 'file',
    })
    writeTextMock.mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: writeTextMock },
      configurable: true,
    })
  })

  afterEach(() => {
    resetRemediationCopySettingForTests()
  })

  it('ON/OFF switch: hides 42-rule panel when OFF while preserving baseline suggestion and 03-01-01 draft', async () => {
    setRemediationCopySettingStateForTests({ enabled: false, loaded: true, canManage: true })
    const wrapper = mount(QcRemediationSuggestion, {
      props: {
        suggestion: BASE_SUGGESTION,
        status: 'non_compliant',
        ruleId: 'LX0609-08-01-02',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(wrapper.find('.qc-remediation-sections').exists()).toBe(true)
    expect(wrapper.find('[data-testid="qc-remediation-copy-panel"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)
    expect(requestLuxian0609RemediationCopy).not.toHaveBeenCalled()

    // 03-01-01 传统会诊草稿在 42 条开关关闭时依然完整保留
    vi.mocked(requestLuxian0609RemediationDraft).mockResolvedValueOnce({
      success: true,
      data: { available: true, rule_id: 'LX0609-03-01-01', draft: '原有会诊整改草稿内容。' },
    })
    const consultWrapper = mount(QcRemediationSuggestion, {
      props: {
        suggestion: BASE_SUGGESTION,
        status: 'non_compliant',
        ruleId: 'LX0609-03-01-01',
        recordContext: RECORD_CONTEXT,
      },
    })
    expect(consultWrapper.find('[data-testid="qc-remediation-draft"]').exists()).toBe(true)
    await consultWrapper.find('[data-testid="qc-remediation-draft-request"]').trigger('click')
    await flushPromises()
    expect(consultWrapper.find('[data-testid="qc-remediation-draft-text"]').text()).toBe(
      '原有会诊整改草稿内容。',
    )
    expect(requestLuxian0609RemediationCopy).not.toHaveBeenCalled()
  })

  it('backend OFF response (enabled=false, feature_disabled) hides panel defensively', async () => {
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        enabled: false,
        available: false,
        reason: 'feature_disabled',
        mode: 'none',
        can_copy: false,
      }),
    })
    const wrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-08-01-02',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="qc-remediation-copy-panel"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)
  })

  it('status priority: compliant / not_applicable / not_executed / technical_error render no copy UI', async () => {
    for (const status of ['compliant', 'not_applicable', 'not_executed', 'technical_error']) {
      const wrapper = mount(QcRemediationSuggestion, {
        props: {
          suggestion: BASE_SUGGESTION,
          status,
          ruleId: 'LX0609-08-01-02',
          recordContext: RECORD_CONTEXT,
        },
      })
      await flushPromises()
      expect(wrapper.find('[data-testid="qc-remediation-copy-panel"]').exists()).toBe(false)
      expect(wrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)
      if (status === 'technical_error') {
        expect(wrapper.find('.qc-remediation-title').text()).toBe('排查建议')
      }
    }
    expect(requestLuxian0609RemediationCopy).not.toHaveBeenCalled()
  })

  it('Group A (08-01-02): multi-drug selection, doubtful dose/unit warning without auto-correct, clipboard-only copy', async () => {
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-08-01-02',
        rule_group: 'A',
        mode: 'copy_supplement',
        can_copy: true,
        copy_button_label: '复制补写文字',
        selection_mode: 'multiple',
        candidates: [
          {
            id: 'drug_1',
            label: '阿司匹林肠溶片',
            summary: '100mg 口服 qd',
            copy_fragment: '阿司匹林肠溶片 100mg 口服 每日1次',
            selected_by_default: false,
            source_label: '出院带药处方',
            record_time: '2026-08-10 08:30',
            fields: [
              {
                key: 'dose_1',
                label: '单次剂量',
                value: '1盒（疑义）',
                doubtful: true,
                doubt_reason: '处方单位为包装规格，未自动换算，请医师核对单次服药剂量',
              },
            ],
            warnings: ['单次剂量疑似为包装规格，请医师核对后书写。'],
          },
          {
            id: 'drug_2',
            label: '阿托伐他汀钙片',
            summary: '20mg 口服 qn',
            copy_fragment: '阿托伐他汀钙片 20mg 口服 每晚1次',
            selected_by_default: false,
            source_label: '出院带药处方',
            record_time: '2026-08-10 08:30',
          },
        ],
        copy_template: {
          kind: 'candidate_join',
          prefix: '出院带药：',
          separator: '；',
          suffix: '。',
        },
      }),
    })

    const wrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-08-01-02',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(wrapper.get('[data-testid="qc-remediation-copy-location"]').text()).toBe(
      '出院记录出院带药明细',
    )
    expect(wrapper.get('[data-testid="qc-remediation-copy-material-source"]').text()).toBe(
      '基于本次任务冻结资料',
    )
    expect(wrapper.text()).toContain('待核对')
    expect(wrapper.text()).toContain('包装规格')

    // 未勾选任何药品前按钮禁用
    const copyBtn = wrapper.get('[data-testid="qc-remediation-copy-btn"]')
    expect(copyBtn.text()).toBe('复制补写文字')
    expect(copyBtn.attributes('disabled')).toBeDefined()

    // 勾选第1个药品
    await wrapper
      .get('[data-testid="qc-remediation-copy-candidate-drug_1"] input')
      .setValue(true)
    expect(wrapper.get('[data-testid="qc-remediation-copy-preview"]').text()).toBe(
      '出院带药：阿司匹林肠溶片 100mg 口服 每日1次。',
    )
    expect(copyBtn.attributes('disabled')).toBeUndefined()

    // 勾选第2个药品，组装两条
    await wrapper
      .get('[data-testid="qc-remediation-copy-candidate-drug_2"] input')
      .setValue(true)
    expect(wrapper.get('[data-testid="qc-remediation-copy-preview"]').text()).toBe(
      '出院带药：阿司匹林肠溶片 100mg 口服 每日1次；阿托伐他汀钙片 20mg 口服 每晚1次。',
    )

    // 点击复制仅调用剪贴板，展示不写回病历提示
    await copyBtn.trigger('click')
    await flushPromises()
    expect(writeTextMock).toHaveBeenCalledTimes(1)
    expect(writeTextMock).toHaveBeenCalledWith(
      '出院带药：阿司匹林肠溶片 100mg 口服 每日1次；阿托伐他汀钙片 20mg 口服 每晚1次。',
    )
    expect(wrapper.get('[data-testid="qc-remediation-copy-notice"]').text()).toContain(
      '不会写回病历或自动标记已整改',
    )
  })

  it('Group A (06-02-03): single specimen radio selection updates copy preview', async () => {
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-06-02-03',
        rule_group: 'A',
        mode: 'copy_supplement',
        can_copy: true,
        copy_button_label: '复制补写文字',
        selection_mode: 'single',
        candidates: [
          {
            id: 'spec_1',
            label: '胃窦活检标本',
            copy_fragment: '2026-08-05 病理报告（胃窦活检）：慢性萎缩性胃炎',
            selected_by_default: true,
          },
          {
            id: 'spec_2',
            label: '胃角活检标本',
            copy_fragment: '2026-08-05 病理报告（胃角活检）：中度肠化',
            selected_by_default: false,
          },
        ],
        copy_template: { kind: 'candidate_join', suffix: '。' },
      }),
    })

    const wrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-06-02-03',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(wrapper.get('[data-testid="qc-remediation-copy-preview"]').text()).toContain('胃窦活检')
    await wrapper
      .get('[data-testid="qc-remediation-copy-candidate-spec_2"] input')
      .setValue(true)
    expect(wrapper.get('[data-testid="qc-remediation-copy-preview"]').text()).toBe(
      '2026-08-05 病理报告（胃角活检）：中度肠化。',
    )
  })

  it('Group B (03-01-05): per-opinion status selector and mandatory reason for not_adopted', async () => {
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-03-01-05',
        rule_group: 'B',
        mode: 'verify_then_copy',
        can_copy: true,
        copy_button_label: '核对后复制',
        target_location: '日常病程记录（会诊执行情况）',
        guidance: '请逐条确认会诊意见落实情况后再复制补写。',
        confirm_fields: [
          {
            key: 'op_1',
            label: '第1条会诊意见',
            kind: 'opinion_status',
            required: true,
            source_text: '建议复查心电图',
            options: [
              { value: 'executed', label: '已执行' },
              { value: 'scheduled', label: '已安排' },
              { value: 'not_adopted', label: '未采纳及原因' },
            ],
            reason_required_when: 'not_adopted',
            reason_placeholder: '请填写未采纳原因',
          },
          {
            key: 'op_2',
            label: '第2条会诊意见',
            kind: 'opinion_status',
            required: true,
            source_text: '建议加用抗凝药物',
            options: [
              { value: 'executed', label: '已执行' },
              { value: 'scheduled', label: '已安排' },
              { value: 'not_adopted', label: '未采纳及原因' },
            ],
            reason_required_when: 'not_adopted',
            reason_placeholder: '请填写未采纳原因',
          },
        ],
        copy_template: {
          kind: 'opinion_list',
          prefix: '会诊意见落实情况：\n',
          separator: '\n',
        },
      }),
    })

    const wrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-03-01-05',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    const copyBtn = wrapper.get('[data-testid="qc-remediation-copy-btn"]')
    expect(copyBtn.text()).toBe('核对后复制')
    expect(copyBtn.attributes('disabled')).toBeDefined()

    // 第1条选「已执行」
    await wrapper
      .get('[data-testid="qc-remediation-copy-field-op_1"] input[value="executed"]')
      .setValue(true)
    // 第2条选「未采纳及原因」但尚未填写原因，按钮仍应禁用
    await wrapper
      .get('[data-testid="qc-remediation-copy-field-op_2"] input[value="not_adopted"]')
      .setValue(true)
    expect(wrapper.find('[data-testid="qc-remediation-copy-reason-op_2"]').exists()).toBe(true)
    expect(copyBtn.attributes('disabled')).toBeDefined()

    // 填写未采纳原因后按钮启用
    await wrapper
      .get('[data-testid="qc-remediation-copy-reason-op_2"]')
      .setValue('患者存在活动性出血风险，暂缓抗凝')
    expect(copyBtn.attributes('disabled')).toBeUndefined()

    const previewText = wrapper.get('[data-testid="qc-remediation-copy-preview"]').text()
    expect(previewText).toContain('建议复查心电图：已执行')
    expect(previewText).toContain('建议加用抗凝药物：未采纳（原因：患者存在活动性出血风险，暂缓抗凝）')
  })

  it('Group B (05-02-01 / 06-01-01): side-by-side discrepancy table and doctor-filled text field', async () => {
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-05-02-01',
        rule_group: 'B',
        mode: 'verify_then_copy',
        can_copy: true,
        copy_button_label: '核对后复制',
        comparison_rows: [
          {
            field_label: '抗菌药物名称',
            left_label: '医嘱记录',
            left_value: '头孢曲松钠 2g ivgtt qd',
            right_label: '病程记录',
            right_value: '未见相应调整说明',
            conflict: true,
          },
        ],
        confirm_fields: [
          {
            key: 'rationale',
            label: '用药调整依据',
            kind: 'text',
            required: true,
            placeholder: '请结合实际病情填写调整依据',
          },
        ],
        copy_template: {
          kind: 'field_assembly',
          template: '抗菌药物调整记录（头孢曲松钠）：{rationale}。',
        },
      }),
    })

    const wrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-05-02-01',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="qc-remediation-copy-comparison"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('头孢曲松钠 2g ivgtt qd')
    expect(wrapper.text()).toContain('存在差异')

    const copyBtn = wrapper.get('[data-testid="qc-remediation-copy-btn"]')
    expect(copyBtn.attributes('disabled')).toBeDefined()

    await wrapper
      .get('[data-testid="qc-remediation-copy-input-rationale"]')
      .setValue('结合血象升高及肺部感染进展调整用药')
    expect(copyBtn.attributes('disabled')).toBeUndefined()
    expect(wrapper.get('[data-testid="qc-remediation-copy-preview"]').text()).toBe(
      '抗菌药物调整记录（头孢曲松钠）：结合血象升高及肺部感染进展调整用药。',
    )
  })

  it('same-rule branching (08-02-02): opinion present allows verify-then-copy vs data_gap verify-only without default approval', async () => {
    // 分支 1：data_gap 资料待核实，绝不展示复制按钮、绝不编造「上级医师同意出院」
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-08-02-02',
        rule_group: 'B',
        status: 'data_gap',
        mode: 'data_gap_verify',
        can_copy: false,
        copy_button_label: '',
        data_gap_guidance: {
          proved_facts: ['已检索到 2026-08-09 日常病程记录'],
          missing_items: ['出院前72小时内上级医师查房意见缺失或未接入'],
          verify_locations: ['住院病程记录 / 上级医师查房记录'],
          coverage_unproven_notice: '当前无法证明院内未记录，仅说明已获取资料覆盖不足。',
        },
        copy_template: null,
      }),
    })

    const gapWrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-08-02-02',
        status: 'data_gap',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(gapWrapper.find('[data-testid="qc-remediation-copy-data-gap"]').exists()).toBe(true)
    expect(gapWrapper.text()).toContain('已有资料可证明')
    expect(gapWrapper.text()).toContain('尚缺核实资料')
    expect(gapWrapper.text()).toContain('建议核实位置')
    expect(gapWrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)
    expect(gapWrapper.text()).not.toContain('上级医师同意出院')

    // 分支 2：non_compliant 且窗内存在明确上级医师意见 -> 可核对后复制
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-08-02-02',
        rule_group: 'B',
        status: 'non_compliant',
        mode: 'verify_then_copy',
        can_copy: true,
        copy_button_label: '核对后复制',
        verified_facts: [
          {
            key: 'superior_opinion',
            label: '上级医师意见',
            value: '2026-08-09 主任医师查房：病情稳定，准予明日出院。',
            source_label: '上级医师查房记录',
            record_time: '2026-08-09 10:00',
          },
        ],
        copy_template: {
          kind: 'static',
          base_text: '据2026-08-09上级医师查房记录：病情稳定，准予出院。',
        },
      }),
    })

    const copyWrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-08-02-02',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(copyWrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(true)
    expect(copyWrapper.get('[data-testid="qc-remediation-copy-btn"]').text()).toBe('核对后复制')
  })

  it('Group C (12-01-02): shows comparison, blocks copy when no new material, allows snippet copy when new material exists', async () => {
    // 无新增资料时阻断复制
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-12-01-02',
        rule_group: 'C',
        mode: 'copy_verified_facts',
        can_copy: false,
        copy_button_label: '复制已核实资料',
        copy_blocked_reason: 'no_new_material',
        comparison_rows: [
          {
            field_label: '病程正文',
            left_label: '前次病程',
            left_value: '患者神清，生命体征平稳。',
            right_label: '本次病程',
            right_value: '患者神清，生命体征平稳。',
            conflict: true,
          },
        ],
      }),
    })

    const blockedWrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-12-01-02',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(blockedWrapper.find('[data-testid="qc-remediation-copy-comparison"]').exists()).toBe(true)
    expect(blockedWrapper.get('[data-testid="qc-remediation-copy-blocked"]').text()).toContain(
      '未发现有明确证据支撑的新增病情变化',
    )
    expect(blockedWrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)

    // 存在有证据支撑的新增变化 -> 允许复制已核实资料，并展示片段提示
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-12-01-02',
        rule_group: 'C',
        mode: 'copy_verified_facts',
        can_copy: true,
        copy_button_label: '复制已核实资料',
        snippet_only_notice: '仅提供新增已核实检验资料片段，不能替代完整病程记录书写。',
        copy_template: {
          kind: 'static',
          base_text: '2026-08-09 复查血常规：WBC 12.6×10^9/L。',
        },
      }),
    })

    const allowedWrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-12-01-02',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(allowedWrapper.get('[data-testid="qc-remediation-copy-snippet-notice"]').text()).toContain(
      '不能替代完整病程记录书写',
    )
    expect(allowedWrapper.get('[data-testid="qc-remediation-copy-btn"]').text()).toBe(
      '复制已核实资料',
    )
  })

  it('Group D (01-01-01): guidance-only without copy button and emits locate-evidence on clicking evidence ref', async () => {
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-01-01-01',
        rule_group: 'D',
        mode: 'guidance_only',
        can_copy: false,
        copy_button_label: '',
        target_location: '入院记录完成时间',
        guidance: '入院记录完成时间超过入院后24小时，请核对时间依据，不得倒签。',
        guidance_action_label: '核对时间依据',
        verified_facts: [
          { key: 'anchor', label: '入院时间', value: '2026-08-01 08:00' },
          { key: 'observed', label: '入院记录时间', value: '2026-08-02 10:30' },
        ],
        copy_template: null,
      }),
    })

    const wrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-01-01-01',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('核对时间依据')
    expect(wrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)

    await wrapper.get('[data-testid="qc-remediation-copy-evidence-btn"]').trigger('click')
    expect(wrapper.find('[data-testid="qc-remediation-copy-evidence-detail"]').exists()).toBe(true)
    expect(wrapper.emitted('locate-evidence')).toHaveLength(1)
    expect(wrapper.emitted('locate-evidence')?.[0]?.[0]).toMatchObject({
      source_ref: 'src_000000000000000000000001',
      source_type: 'discharge_record',
    })
  })

  it('Group D (04-04-03): QcRemediationSuggestion mounts guidance-only panel for non_compliant anesthesia record without copy button', async () => {
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-04-04-03',
        rule_group: 'D',
        status: 'non_compliant',
        reason_code: 'required_document_missing',
        mode: 'guidance_only',
        can_copy: false,
        copy_button_label: '',
        copy_blocked_reason: 'guidance_only_rule',
        target_location: '麻醉记录单',
        guidance: '请核对非局麻手术对应的正式麻醉记录单归档及麻醉方式、用药与生命体征记录，不提供麻醉记录代写复制。',
        guidance_action_label: '查看依据',
        verified_facts: [
          { key: 'failure_kind', label: '核查发现', value: '缺少对应麻醉记录单', source_label: '手术文书核查' },
          { key: 'checked_sources', label: '已核对文书来源', value: '麻醉记录单', source_label: '手术文书核查' },
        ],
        warnings: ['本规则属于手术及麻醉核心文书存在性与参会核查，仅提供归档与核对指引，不提供代写复制。'],
        copy_template: null,
        clipboard_notice: '',
      }),
    })

    const wrapper = mount(QcRemediationSuggestion, {
      props: {
        suggestion: '修改对象：麻醉记录单\n需要补充：麻醉方式、用药、生命体征及术中事件',
        status: 'non_compliant',
        ruleId: 'LX0609-04-04-03',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(requestLuxian0609RemediationCopy).toHaveBeenCalledTimes(1)
    expect(requestLuxian0609RemediationCopy).toHaveBeenCalledWith(
      expect.objectContaining({ rule_id: 'LX0609-04-04-03' }),
      expect.any(Object),
    )
    expect(wrapper.find('[data-testid="qc-remediation-copy-panel"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('仅展示核对指引')
    expect(wrapper.text()).toContain('麻醉记录单')
    expect(wrapper.text()).toContain('缺少对应麻醉记录单')
    expect(wrapper.text()).toContain('不提供麻醉记录代写复制')
    expect(wrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)
  })

  it('clipboard failure shows graceful manual-copy fallback notice', async () => {
    writeTextMock.mockRejectedValueOnce(new Error('denied'))
    const execCommandSpy = vi.fn().mockReturnValue(false)
    Object.defineProperty(document, 'execCommand', {
      value: execCommandSpy,
      configurable: true,
    })

    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload(),
    })

    const wrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-08-01-02',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    await wrapper.get('[data-testid="qc-remediation-copy-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="qc-remediation-copy-notice"]').text()).toContain(
      '未能自动写入剪贴板',
    )
  })

  it('Paused death rule (04-02-08) hides panel; Group A conflicting facts & Group C (10-03-01) order-only & historical snapshot missing block copy', async () => {
    // 04-02-08 已暂停：不展示复制面板，不发请求
    const pausedWrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-04-02-08',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()
    expect(pausedWrapper.find('[data-testid="qc-remediation-copy-panel"]').exists()).toBe(false)
    expect(requestLuxian0609RemediationCopy).not.toHaveBeenCalled()

    // Group A (06-01-04) 存在事实冲突时阻断复制并展示冲突对比
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-06-01-04',
        rule_group: 'A',
        mode: 'copy_supplement',
        can_copy: false,
        copy_blocked_reason: 'conflicting_facts',
        comparison_rows: [
          {
            field_label: '报告时间',
            left_label: '检查报告',
            left_value: '2026-08-10 09:10',
            right_label: '病程记录',
            right_value: '2026-08-10 09:25',
            conflict: true,
          },
        ],
      }),
    })
    const conflictWrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-06-01-04',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()
    expect(conflictWrapper.get('[data-testid="qc-remediation-copy-blocked"]').text()).toContain(
      '冲突',
    )
    expect(conflictWrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)

    // 10-03-01 仅有医嘱无执行记录
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-10-03-01',
        rule_group: 'C',
        mode: 'copy_verified_facts',
        can_copy: false,
        copy_blocked_reason: 'order_only_without_execution',
      }),
    })
    const orderOnlyWrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-10-03-01',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()
    expect(orderOnlyWrapper.get('[data-testid="qc-remediation-copy-blocked"]').text()).toContain(
      '仅有医嘱记录',
    )
    expect(orderOnlyWrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)

    // 历史任务无冻结快照时禁止回退并阻断复制
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-06-01-04',
        rule_group: 'A',
        mode: 'copy_supplement',
        can_copy: false,
        copy_blocked_reason: 'historical_material_snapshot_missing',
        material_source: 'saved_result_only',
      }),
    })
    const histWrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-06-01-04',
        status: 'non_compliant',
        recordContext: { jobId: 'job-old', recordRef: 'rec_001', resultView: 'job' },
      },
    })
    await flushPromises()
    expect(requestLuxian0609RemediationCopy).toHaveBeenLastCalledWith(
      {
        rule_id: 'LX0609-06-01-04',
        job_id: 'job-old',
        record_ref: 'rec_001',
        result_view: 'job',
      },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    )
    expect(histWrapper.get('[data-testid="qc-remediation-copy-material-source"]').text()).toBe(
      '基于已保存质控结果',
    )
    expect(histWrapper.get('[data-testid="qc-remediation-copy-blocked"]').text()).toContain(
      '冻结病历资料',
    )
    expect(histWrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)
  })

  it('Group B (12-01-01): selectable traceable case features assemble preview with select-all/clear controls', async () => {
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-12-01-01',
        rule_group: 'B',
        mode: 'verify_then_copy',
        can_copy: true,
        copy_button_label: '核对后复制',
        selection_mode: 'multiple',
        candidates: [
          {
            id: 'feat_1',
            label: '病史特点',
            copy_fragment: '老年男性，反复胸闷3天入院',
            source_label: '入院记录',
            selected_by_default: true,
          },
          {
            id: 'feat_2',
            label: '关键检查',
            copy_fragment: '心电图示ST段压低',
            source_label: '检查报告',
            selected_by_default: false,
          },
        ],
        copy_template: { kind: 'candidate_join', prefix: '病例特点：', separator: '；', suffix: '。' },
      }),
    })

    const wrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-12-01-01',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(wrapper.get('[data-testid="qc-remediation-copy-preview"]').text()).toBe(
      '病例特点：老年男性，反复胸闷3天入院。',
    )
    await wrapper.get('[data-testid="qc-remediation-copy-select-all"]').trigger('click')
    expect(wrapper.get('[data-testid="qc-remediation-copy-preview"]').text()).toBe(
      '病例特点：老年男性，反复胸闷3天入院；心电图示ST段压低。',
    )
    await wrapper.get('[data-testid="qc-remediation-copy-clear-all"]').trigger('click')
    expect(wrapper.get('[data-testid="qc-remediation-copy-btn"]').attributes('disabled')).toBeDefined()
  })

  it('single-report Group A (selection_mode=none, 1 candidate) hides candidate selector and keeps copy preview', async () => {
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-06-01-04',
        rule_group: 'A',
        mode: 'copy_supplement',
        can_copy: true,
        copy_button_label: '复制补写文字',
        selection_mode: 'none',
        candidates: [
          {
            id: 'img_1',
            label: '胸部CT平扫',
            copy_fragment: '2026-08-05 胸部CT平扫示：右肺下叶炎症',
            selected_by_default: true,
          },
        ],
        copy_template: {
          kind: 'static',
          base_text: '2026-08-05 胸部CT平扫示：右肺下叶炎症。',
        },
      }),
    })

    const wrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-06-01-04',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="qc-remediation-copy-candidates"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="qc-remediation-copy-preview"]').text()).toBe(
      '2026-08-05 胸部CT平扫示：右肺下叶炎症。',
    )
    expect(wrapper.get('[data-testid="qc-remediation-copy-btn"]').attributes('disabled')).toBeUndefined()
  })

  it('blocked non_compliant rule (08-02-02 no_verifiable_senior_opinion_in_window) renders data_gap_guidance without copy button', async () => {
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload({
        rule_id: 'LX0609-08-02-02',
        rule_group: 'B',
        status: 'non_compliant',
        mode: 'verify_then_copy',
        can_copy: false,
        copy_blocked_reason: 'no_verifiable_senior_opinion_in_window',
        data_gap_guidance: {
          proved_facts: ['已检索出院前72小时病程记录共2份'],
          missing_items: ['窗口内未见上级医师明确出院意见'],
          verify_locations: ['住院病程记录 / 上级医师查房记录'],
          coverage_unproven_notice: '严禁默认生成上级医师同意出院，请先核对原始查房记录。',
        },
        copy_template: null,
      }),
    })

    const wrapper = mount(QcRemediationCopyPanel, {
      props: {
        ruleId: 'LX0609-08-02-02',
        status: 'non_compliant',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="qc-remediation-copy-blocked"]').text()).toContain(
      '未找到可核实的上级医师明确意见',
    )
    const blockedGuidance = wrapper.get('[data-testid="qc-remediation-copy-blocked-guidance"]')
    expect(blockedGuidance.text()).toContain('已检索出院前72小时病程记录共2份')
    expect(blockedGuidance.text()).toContain('窗口内未见上级医师明确出院意见')
    expect(blockedGuidance.text()).toContain('住院病程记录 / 上级医师查房记录')
  })

  it('QcRemediationSuggestion with empty suggestion auto-loads switch setting and shows copy panel when ON', async () => {
    resetRemediationCopySettingForTests()
    vi.mocked(getLuxian0609RemediationCopySettings).mockResolvedValueOnce({
      success: true,
      data: {
        enabled: true,
        source: 'file',
        revision: 1,
        updated_at: null,
        updated_by: null,
        can_manage: false,
      },
    })
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValueOnce({
      success: true,
      data: buildPayload(),
    })

    const wrapper = mount(QcRemediationSuggestion, {
      props: {
        suggestion: '',
        status: 'non_compliant',
        ruleId: 'LX0609-08-01-02',
        recordContext: RECORD_CONTEXT,
      },
    })
    await flushPromises()

    expect(getLuxian0609RemediationCopySettings).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-testid="qc-remediation-copy-panel"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(true)
  })
})

describe('QcRemediationCopyToggle ON/OFF control', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    resetRemediationCopySettingForTests()
  })

  afterEach(() => {
    resetRemediationCopySettingForTests()
  })

  it('renders switch only when can_manage is true and toggles ON <-> OFF via API', async () => {
    vi.mocked(getLuxian0609RemediationCopySettings).mockResolvedValueOnce({
      success: true,
      data: {
        enabled: true,
        source: 'file',
        revision: 3,
        updated_at: null,
        updated_by: 'admin',
        can_manage: true,
      },
    })
    vi.mocked(updateLuxian0609RemediationCopySettings).mockResolvedValueOnce({
      success: true,
      data: {
        enabled: false,
        source: 'file',
        revision: 4,
        updated_at: '2026-12-02T10:00:00Z',
        updated_by: 'admin',
        can_manage: true,
      },
    })

    const wrapper = mount(QcRemediationCopyToggle, { props: { variant: 'card' } })
    await flushPromises()

    const switchBtn = wrapper.get('[data-testid="remediation-copy-switch-btn"]')
    expect(switchBtn.attributes('aria-checked')).toBe('true')
    expect(wrapper.get('[data-testid="remediation-copy-toggle-meta"]').text()).toContain('已开启')

    await switchBtn.trigger('click')
    await flushPromises()

    expect(updateLuxian0609RemediationCopySettings).toHaveBeenCalledWith({
      enabled: false,
      expected_revision: 3,
    })
    expect(switchBtn.attributes('aria-checked')).toBe('false')
    expect(wrapper.get('[data-testid="remediation-copy-toggle-meta"]').text()).toContain('已关闭')
  })

  it('hides switch completely for non-manager roles (can_manage=false)', async () => {
    vi.mocked(getLuxian0609RemediationCopySettings).mockResolvedValueOnce({
      success: true,
      data: {
        enabled: true,
        source: 'environment',
        revision: 0,
        updated_at: null,
        updated_by: null,
        can_manage: false,
      },
    })

    const wrapper = mount(QcRemediationCopyToggle, { props: { variant: 'compact' } })
    await flushPromises()

    expect(wrapper.find('[data-testid="remediation-copy-toggle"]').exists()).toBe(false)
  })

  it('refreshes settings cleanly on 409 revision conflict without faking toggled state', async () => {
    vi.mocked(getLuxian0609RemediationCopySettings)
      .mockResolvedValueOnce({
        success: true,
        data: {
          enabled: true,
          source: 'file',
          revision: 1,
          updated_at: null,
          updated_by: 'admin',
          can_manage: true,
        },
      })
      .mockResolvedValueOnce({
        success: true,
        data: {
          enabled: true,
          source: 'file',
          revision: 2,
          updated_at: '2026-12-02T10:05:00Z',
          updated_by: 'admin-2',
          can_manage: true,
        },
      })
    vi.mocked(updateLuxian0609RemediationCopySettings).mockResolvedValueOnce({
      success: false,
      status: 409,
      message: '配置版本冲突',
    })

    const wrapper = mount(QcRemediationCopyToggle, { props: { variant: 'card' } })
    await flushPromises()

    await wrapper.get('[data-testid="remediation-copy-switch-btn"]').trigger('click')
    await flushPromises()

    expect(wrapper.get('[data-testid="remediation-copy-switch-btn"]').attributes('aria-checked')).toBe(
      'true',
    )
    expect(wrapper.get('[data-testid="remediation-copy-toggle-meta"]').text()).toContain(
      '配置版本 2',
    )
    expect(wrapper.get('[data-testid="remediation-copy-toggle-feedback"]').text()).toContain(
      '冲突',
    )
  })
})
