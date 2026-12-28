import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  resetRemediationCopySettingForTests,
} from '@/composables/useRemediationCopySetting'
import {
  getLuxian0609RemediationCopySettings,
  requestLuxian0609RemediationCopy,
  updateLuxian0609RemediationCopySettings,
  type Luxian0609RemediationCopyPayload,
} from '@/services/luxian-remediation-copy-service'
import SingleRecordQcResultPanel from '@/views/workstation-v4/customer-sample-validation/SingleRecordQcResultPanel.vue'
import QcRuntimeSettingsPanel from '@/views/workstation-v4/components/system-config/QcRuntimeSettingsPanel.vue'
import { getQcRuntimeSettings } from '@/api/qcRuntimeSettings'

enableAutoUnmount(afterEach)

const authState = reactive({
  user: { id: 'admin-1', is_demo_account: false, role: 'super_admin' },
  userRoles: ['super_admin'],
})

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => authState,
}))

vi.mock('@/services/luxian-remediation-copy-service', () => ({
  getLuxian0609RemediationCopySettings: vi.fn(),
  updateLuxian0609RemediationCopySettings: vi.fn(),
  requestLuxian0609RemediationCopy: vi.fn(),
}))

vi.mock('@/api/qcRuntimeSettings', () => ({
  getQcRuntimeSettings: vi.fn(),
  checkQcRuntimeSettings: vi.fn(),
  saveQcRuntimeSettings: vi.fn(),
}))

function buildSamplePayload(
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
    guidance: '请按处方补全缺失带药明细。',
    guidance_action_label: '查看依据',
    evidence_links: [
      {
        source_ref: 'src_0000000000000000000000aa',
        source_type: 'discharge_record',
        source_label: '出院记录',
        record_time: '2026-08-10 09:00',
        excerpt: '出院带药未写明疗程。',
      },
    ],
    verified_facts: [],
    candidates: [],
    selection_mode: 'none',
    comparison_rows: [],
    confirm_fields: [],
    copy_template: {
      kind: 'static',
      base_text: '出院带药：阿司匹林肠溶片 100mg 口服 每日1次，共14天。',
    },
    data_gap_guidance: null,
    warnings: [],
    snippet_only_notice: '',
    clipboard_notice: '已复制到剪贴板，请核对后在病历系统中粘贴书写；复制不会写回病历或自动标记已整改',
    material_source: 'frozen_job_snapshot',
    job_id: 'job-99',
    ...overrides,
  }
}

describe('QcRemediationCopy surface integration', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    resetRemediationCopySettingForTests()
    authState.user = { id: 'admin-1', is_demo_account: false, role: 'super_admin' }
    authState.userRoles = ['super_admin']
  })

  afterEach(() => {
    resetRemediationCopySettingForTests()
  })

  it('SingleRecordQcResultPanel wires locate-evidence and hides copy panel immediately when manager toggles OFF', async () => {
    vi.mocked(getLuxian0609RemediationCopySettings).mockResolvedValue({
      success: true,
      data: {
        enabled: true,
        source: 'file',
        revision: 1,
        updated_at: null,
        updated_by: 'admin-1',
        can_manage: true,
      },
    })
    vi.mocked(updateLuxian0609RemediationCopySettings).mockResolvedValue({
      success: true,
      data: {
        enabled: false,
        source: 'file',
        revision: 2,
        updated_at: '2026-12-02T10:10:00Z',
        updated_by: 'admin-1',
        can_manage: true,
      },
    })
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValue({
      success: true,
      data: buildSamplePayload(),
    })

    const wrapper = mount(SingleRecordQcResultPanel, {
      props: {
        items: [
          {
            rule_id: 'LX0609-08-01-02',
            rule_name: '出院带药明细完整性',
            status: 'non_compliant',
            conclusion: '出院记录缺少完整出院带药用法用量。',
            suggestion: '修改对象：出院记录\n需要补充：带药用法用量\n推荐写法：补全处方明细。\n注意事项：请核对原处方。',
          },
        ],
        debugContext: {
          instituteId: 'LX-HOSP',
          patientId: 'P-1',
          visitId: 'V-1',
          jobId: 'job-99',
          recordRef: 'rec_99',
        },
      },
    })
    await flushPromises()

    // 管理员可见右上角紧凑开关
    expect(wrapper.find('[data-testid="remediation-copy-switch-btn"]').exists()).toBe(true)

    // 展开该条结果
    await wrapper.get('[data-testid="single-record-result-toggle"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="qc-remediation-copy-panel"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="qc-remediation-copy-btn"]').text()).toBe('复制补写文字')

    // 点击依据按钮触发父级 locate-evidence
    await wrapper.get('[data-testid="qc-remediation-copy-evidence-btn"]').trigger('click')
    expect(wrapper.emitted('locate-evidence')).toHaveLength(1)
    expect(wrapper.emitted('locate-evidence')?.[0]?.[0]).toMatchObject({
      source_ref: 'src_0000000000000000000000aa',
    })

    // 管理员一键关闭开关后，42条复制辅助区立即隐藏，基础修改建议仍在
    await wrapper.get('[data-testid="remediation-copy-switch-btn"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="qc-remediation-copy-panel"]').exists()).toBe(false)
    expect(wrapper.find('.qc-remediation-sections').exists()).toBe(true)
  })

  it.each([
    ['LX0609-04-01-04', '术前小结缺少拟施麻醉方式'],
    ['LX0609-04-01-05', '术前讨论记录未体现参会人员的具体讨论意见'],
    ['LX0609-08-01-05', '诊疗经过未写明病情演变'],
    ['LX0609-09-01-02', '抢救记录未写明抢救结果'],
  ])('shows verified details and only one identical suggestion for %s', async (ruleId, title) => {
    vi.mocked(getLuxian0609RemediationCopySettings).mockResolvedValue({
      success: true,
      data: { enabled: true, source: 'file', revision: 1, updated_at: null, updated_by: null, can_manage: true },
    })
    const suggestion = '请对照对应文书，按实际情况补充。'
    const detail = '本次核查确认缺少相应内容。'
    vi.mocked(requestLuxian0609RemediationCopy).mockResolvedValue({
      success: true,
      data: buildSamplePayload({
        rule_id: ruleId, rule_group: 'D', mode: 'guidance_only', can_copy: false,
        copy_template: null, guidance: suggestion,
        verified_facts: [{ key: 'content_review', label: '核对说明', value: '请逐份核对' }],
      }),
    })
    const wrapper = mount(SingleRecordQcResultPanel, {
      props: {
        items: [{
          rule_id: ruleId, rule_name: '内容不完整', status: 'non_compliant',
          conclusion: title + '\n核对结果：' + detail, suggestion,
        }],
        debugContext: { instituteId: 'LX-HOSP', patientId: 'P-1', visitId: 'V-1', jobId: 'job-99', recordRef: 'rec_99' },
      },
    })
    await flushPromises()
    expect(wrapper.get('.rule-name').text()).toBe(title)
    expect(wrapper.get('[data-testid="single-record-result-conclusion"]').text()).toBe(detail)
    await wrapper.get('[data-testid="single-record-result-toggle"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="qc-remediation-copy-panel"]').text()).toContain('请逐份核对')
    expect(wrapper.text().split(suggestion)).toHaveLength(2)
    expect(wrapper.find('[data-testid="qc-remediation-copy-btn"]').exists()).toBe(false)
  })

  it.each([
    ['LX0609-04-01-05', '历史结论未提供逐项说明。'],
    ['LX0609-04-01-05', '未拆分的标题\n核对结果：'],
    ['LX0609-08-01-02', '其他规则\n核对结果：保留整句。'],
  ])('preserves original wording outside the new format for %s', (ruleId, conclusion) => {
    const wrapper = mount(SingleRecordQcResultPanel, {
      props: { items: [{ rule_id: ruleId, rule_name: '原始规则', status: 'non_compliant', conclusion }] },
    })
    expect(wrapper.get('.rule-name').text()).toBe('原始规则')
    expect(wrapper.get('[data-testid="single-record-result-conclusion"]').text()).toBe(conclusion)
  })

  it('QcRuntimeSettingsPanel renders remediation-copy switch card alongside RabbitMQ without breaking RabbitMQ controls', async () => {
    vi.mocked(getQcRuntimeSettings).mockResolvedValue({
      rabbitmq_enabled: false,
      effective_mode: 'legacy',
      source: 'file',
      revision: 1,
      updated_at: null,
      readiness: {
        ready: false,
        gateway_checked: false,
        checks: {
          broker_config: false,
          gateway_config: false,
          publisher: false,
          worker: false,
          gateway: false,
        },
      },
    })
    vi.mocked(getLuxian0609RemediationCopySettings).mockResolvedValue({
      success: true,
      data: {
        enabled: true,
        source: 'file',
        revision: 5,
        updated_at: null,
        updated_by: 'admin-1',
        can_manage: true,
      },
    })
    vi.mocked(updateLuxian0609RemediationCopySettings).mockResolvedValue({
      success: true,
      data: {
        enabled: false,
        source: 'file',
        revision: 6,
        updated_at: '2026-12-02T10:15:00Z',
        updated_by: 'admin-1',
        can_manage: true,
      },
    })

    const wrapper = mount(QcRuntimeSettingsPanel)
    await flushPromises()

    expect(wrapper.find('[data-testid="remediation-copy-toggle"]').exists()).toBe(true)
    const switchBtn = wrapper.get('[data-testid="remediation-copy-switch-btn"]')
    expect(switchBtn.attributes('aria-checked')).toBe('true')

    await switchBtn.trigger('click')
    await flushPromises()
    expect(updateLuxian0609RemediationCopySettings).toHaveBeenCalledWith({
      enabled: false,
      expected_revision: 5,
    })
    expect(switchBtn.attributes('aria-checked')).toBe('false')
  })

  it('QcRuntimeSettingsPanel shows remediation-copy switch card for qc_manager role', async () => {
    authState.user = { id: 'qcm-1', is_demo_account: false, role: 'qc_manager' }
    authState.userRoles = ['qc_manager']
    vi.mocked(getLuxian0609RemediationCopySettings).mockResolvedValue({
      success: true,
      data: {
        enabled: true,
        source: 'file',
        revision: 2,
        updated_at: null,
        updated_by: 'qcm-1',
        can_manage: true,
      },
    })

    const wrapper = mount(QcRuntimeSettingsPanel)
    await flushPromises()

    expect(wrapper.find('[data-testid="remediation-copy-toggle"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="remediation-copy-switch-btn"]').attributes('aria-checked')).toBe(
      'true',
    )
  })

  it('Batch drawer resolveRemediationContextForIssue never leaks Patient A coordinates into customer-safe Patient B item', async () => {
    const { useSemanticRulesBatchResultDrawerController } = await import(
      '@/views/workstation-v4/semantic-rules/useSemanticRulesBatchResultDrawerController'
    )
    const controller = useSemanticRulesBatchResultDrawerController({
      open: true,
      batchJobDetailLoading: false,
      close: vi.fn(),
      exportBatchJobReport: vi.fn(),
      getBatchJobStatusTagClass: () => '',
      getBatchJobStatusText: () => '',
      formatDateTime: () => '',
      batchJobDetail: {
        id: 'batch-job-77',
        rule_code: 'LX0609',
        rule_name: '泸县质控',
        scope: 'final',
        status: 'completed',
        created_at: '2026-12-02T09:00:00Z',
        total_records: 2,
        success_count: 2,
        failed_count: 0,
        issue_records: 2,
        rule_results: [
          {
            id: 'rj-1',
            rule_code: 'LX0609-08-01-02',
            rule_name: '出院带药明细完整性',
            status: 'completed',
            issue_records: 2,
            success_count: 2,
            failed_count: 0,
            items: [
              {
                rule_id: 'LX0609-08-01-02',
                rule_code: 'LX0609-08-01-02',
                rule_name: '出院带药明细完整性',
                status: 'non_compliant',
                record_ref: 'rec_A',
                institute_id: 'INST-A',
                patient_id: 'PAT-A',
                visit_id: 'VIS-A',
              },
              {
                rule_id: 'LX0609-08-01-02',
                rule_code: 'LX0609-08-01-02',
                rule_name: '出院带药明细完整性',
                status: 'non_compliant',
                record_ref: 'rec_B',
              },
            ],
          },
        ],
      } as any,
      focusRecordRef: 'rec_A',
      focusInstituteId: 'INST-A',
      focusPatientId: 'PAT-A',
      focusVisitId: 'VIS-A',
    })

    const ctxA = controller.resolveRemediationContextForIssue({
      rule_id: 'LX0609-08-01-02',
      record_ref: 'rec_A',
    } as any)
    expect(ctxA).toEqual({
      instituteId: 'INST-A',
      patientId: 'PAT-A',
      visitId: 'VIS-A',
      recordRef: 'rec_A',
      jobId: 'batch-job-77',
      resultView: 'job',
    })

    // Patient B 缺少原始三坐标时，绝不能继承 Patient A 的坐标，只允许走 job_id + record_ref
    const ctxB = controller.resolveRemediationContextForIssue({
      rule_id: 'LX0609-08-01-02',
      record_ref: 'rec_B',
    } as any)
    expect(ctxB).toEqual({
      instituteId: '',
      patientId: '',
      visitId: '',
      recordRef: 'rec_B',
      jobId: 'batch-job-77',
      resultView: 'job',
    })
  })
})
