import { defineComponent, h, ref } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  computeCopyQcDiff,
  summarizeDiffReceipt,
  type CopyDiffContext,
  type QcDiffRuleResultLike,
} from '../copyQcDiff'
import CopyQcDiffSummaryCard from '../CopyQcDiffSummaryCard.vue'
import type { SingleRecordQcResultPayload } from '../single-record-result-model'

const mockGetLatestRecordResult = vi.fn()
const mockLocateRuleItem = vi.fn().mockResolvedValue(undefined)

vi.mock('@/composables/useQcResultVisibility', () => ({
  useQcResultVisibility: () => ({ confirmedResultsOnly: ref(false) }),
}))

vi.mock('@/services/sichuan-rule-workspace-service', () => ({
  getLatestLuxian0609RecordResult: (...args: unknown[]) => mockGetLatestRecordResult(...args),
  exportLatestLuxian0609RecordResult: vi.fn(),
  getSichuanWorkspaceBatchJob: vi.fn(),
}))

vi.mock('ant-design-vue', () => ({
  message: {
    success: vi.fn(),
    warning: vi.fn(),
    info: vi.fn(),
    error: vi.fn(),
  },
}))

const WorkbenchStub = defineComponent({
  name: 'QCRecordCompareWorkbench',
  props: ['visitId', 'singleRecordItems', 'jobId', 'recordRef'],
  setup(props, { expose }) {
    expose({
      locateRuleItem: mockLocateRuleItem,
      locateEvidence: vi.fn(),
      openDischargePrescription: vi.fn(),
      openDischargeRecord: vi.fn(),
    })
    return () =>
      h('div', {
        'data-testid': 'workbench-stub',
        'data-visit-id': props.visitId || '',
      })
  },
})

const DrawerStub = defineComponent({
  name: 'ADrawer',
  props: ['open'],
  setup(props, { slots }) {
    return () =>
      props.open
        ? h('div', { class: 'a-drawer-stub' }, [
            h('div', { class: 'a-drawer-stub-title' }, slots.title?.()),
            h('div', { class: 'a-drawer-stub-body' }, slots.default?.()),
          ])
        : null
  },
})

import QCRecordResultComparisonDrawer from '../QCRecordResultComparisonDrawer.vue'

describe('copyQcDiff pure diff engine', () => {
  it('matches rules by rule_id and qc_point_id, classifies directions, and sorts deterministically', () => {
    const sourceResults: QcDiffRuleResultLike[] = [
      {
        rule_id: 'LX0609-01-01-01',
        rule_name: '入院记录24小时内完成',
        status: 'compliant',
        conclusion: '入院后 8 小时完成入院记录',
      },
      {
        qc_point_id: 'LX0609-07-01-01',
        qc_point_name: '手术记录24小时内完成',
        status: 'compliant',
        findings: '术后 6 小时完成手术记录',
      },
      {
        rule_id: 'LX0609-03-01-01',
        rule_name: '会诊意见执行',
        status: 'non_compliant',
        conclusion: '会诊建议未开立对应医嘱',
      },
      {
        rule_id: 'LX0609-02-01-01',
        rule_name: '首次病程8小时内完成',
        status: 'compliant',
        conclusion: '入院后 3 小时完成首次病程',
      },
    ]

    const copyResults: QcDiffRuleResultLike[] = [
      {
        rule_id: 'LX0609-01-01-01',
        rule_name: '入院记录24小时内完成',
        status: 'non_compliant',
        conclusion: '入院记录时间晚于入院时间 38 小时，超过 24 小时时限',
      },
      {
        rule_id: 'LX0609-07-01-01',
        rule_name: '手术记录24小时内完成',
        status: 'not_applicable',
        conclusion: '未检测到手术记录，本条不适用',
      },
      {
        rule_id: 'LX0609-03-01-01',
        rule_name: '会诊意见执行',
        status: 'compliant',
        conclusion: '已按会诊建议开立对应医嘱',
      },
      {
        rule_id: 'LX0609-02-01-01',
        rule_name: '首次病程8小时内完成',
        status: 'compliant',
        conclusion: '入院后 3 小时完成首次病程',
      },
    ]

    const result = computeCopyQcDiff({ sourceResults, copyResults })

    expect(result.totalCompared).toBe(4)
    expect(result.unchangedCount).toBe(1)
    expect(result.flippedRules).toHaveLength(3)
    expect(result.newlyFailedCount).toBe(1)
    expect(result.newlyPassedCount).toBe(1)
    expect(result.scopeChangedCount).toBe(1)

    // Deterministic priority: newly_failed -> newly_passed -> scope_changed
    expect(result.flippedRules.map((item) => [item.ruleId, item.direction])).toEqual([
      ['LX0609-01-01-01', 'newly_failed'],
      ['LX0609-03-01-01', 'newly_passed'],
      ['LX0609-07-01-01', 'scope_changed'],
    ])

    expect(result.flippedRules[0]).toMatchObject({
      beforeStatus: 'compliant',
      afterStatus: 'non_compliant',
      beforeStatusLabel: '合规',
      afterStatusLabel: '确定问题',
      beforeReason: '入院后 8 小时完成入院记录',
      afterReason: '入院记录时间晚于入院时间 38 小时，超过 24 小时时限',
    })
  })

  it('produces readable Chinese diff_receipt summaries for delete, update, and insert ops', () => {
    const summary = summarizeDiffReceipt([
      {
        op: 'delete',
        table: 'surgery_record',
        affected_rows: 1,
        source_document_id: 'doc-surg-1',
        document_title: '腹腔镜胆囊切除术记录',
      },
      {
        op: 'update',
        table: 'admission_record',
        affected_rows: 1,
        source_document_id: 'doc-adm-1',
        document_title: '入院记录',
        patched_fields: ['record_datetime', 'record_content'],
      },
      {
        op: 'insert',
        table: 'consultation_record',
        affected_rows: 1,
        row: {
          document_title: '呼吸内科会诊记录',
          record_content: '建议完善胸部CT',
        },
      },
    ])

    expect(summary.totalOps).toBe(3)
    expect(summary.deleteCount).toBe(1)
    expect(summary.updateCount).toBe(1)
    expect(summary.insertCount).toBe(1)
    expect(summary.items[0]).toMatchObject({
      opLabel: '删除文书',
      tableLabel: '手术记录',
      documentTitle: '腹腔镜胆囊切除术记录',
      summaryText: '删除文书 · 手术记录「腹腔镜胆囊切除术记录」',
    })
    expect(summary.items[1]).toMatchObject({
      opLabel: '修改文书',
      tableLabel: '入院记录',
      patchedFieldLabels: ['记录时间', '正文内容'],
      summaryText: '修改文书 · 入院记录「入院记录」（修改字段：记录时间、正文内容）',
    })
    expect(summary.items[2]).toMatchObject({
      opLabel: '新增文书',
      tableLabel: '请会诊执行记录',
      documentTitle: '呼吸内科会诊记录',
      summaryText: '新增文书 · 请会诊执行记录「呼吸内科会诊记录」',
    })
  })
})

describe('CopyQcDiffSummaryCard component', () => {
  it('renders header metadata, diff_ops badges, KPI strip, flipped rules, toggles collapse, and emits select-rule', async () => {
    const context: CopyDiffContext = {
      cloneMode: 'deep_clone_diff',
      sourceRecordLabel: '张三 (ZY2026001)',
      tablesCopiedCount: 24,
      rowsCopiedCount: 4123,
      diffReceipt: [
        {
          op: 'delete',
          table: 'surgery_record',
          affected_rows: 1,
          document_title: '手术记录',
        },
        {
          op: 'update',
          table: 'admission_record',
          affected_rows: 1,
          document_title: '入院记录',
          patched_fields: ['record_time'],
        },
      ],
      sourceResults: [
        {
          rule_id: 'LX0609-01-01-01',
          rule_name: '入院记录24小时内完成',
          status: 'compliant',
          conclusion: '按时完成',
        },
        {
          rule_id: 'LX0609-02-01-01',
          rule_name: '首次病程8小时内完成',
          status: 'compliant',
          conclusion: '按时完成',
        },
      ],
      copyResults: [
        {
          rule_id: 'LX0609-01-01-01',
          rule_name: '入院记录24小时内完成',
          status: 'non_compliant',
          conclusion: '入院记录时间推后 30 小时，超出 24 小时要求',
        },
        {
          rule_id: 'LX0609-02-01-01',
          rule_name: '首次病程8小时内完成',
          status: 'compliant',
          conclusion: '按时完成',
        },
      ],
    }

    const wrapper = mount(CopyQcDiffSummaryCard, {
      props: { context },
    })

    expect(wrapper.text()).toContain('副本差量验证对比')
    expect(wrapper.find('[data-testid="copy-qc-diff-metadata"]').text()).toContain('整表深拷贝')
    expect(wrapper.find('[data-testid="copy-qc-diff-metadata"]').text()).toContain('24 张表')
    expect(wrapper.find('[data-testid="copy-qc-diff-metadata"]').text()).toContain('4,123 行')

    const opBadgesText = wrapper.find('[data-testid="copy-qc-diff-op-badges"]').text()
    expect(opBadgesText).toContain('删除 1')
    expect(opBadgesText).toContain('修改 1')

    expect(wrapper.find('[data-testid="copy-qc-diff-flipped-count"]').text()).toBe('1')
    expect(wrapper.find('[data-testid="copy-qc-diff-unchanged-count"]').text()).toBe('1')
    expect(wrapper.find('[data-testid="copy-qc-diff-total-count"]').text()).toBe('2')

    const receiptRows = wrapper.findAll('[data-testid="copy-qc-diff-receipt-item"]')
    expect(receiptRows).toHaveLength(2)
    expect(receiptRows[0].text()).toContain('删除文书')
    expect(receiptRows[0].text()).toContain('手术记录')
    expect(receiptRows[1].text()).toContain('修改文书')
    expect(receiptRows[1].text()).toContain('记录时间')

    const flippedRows = wrapper.findAll('[data-testid="copy-qc-diff-flipped-row"]')
    expect(flippedRows).toHaveLength(1)
    expect(flippedRows[0].text()).toContain('合规')
    expect(flippedRows[0].text()).toContain('确定问题')
    expect(flippedRows[0].text()).toContain('入院记录时间推后 30 小时')

    await flippedRows[0].trigger('click')
    expect(wrapper.emitted('select-rule')).toEqual([['LX0609-01-01-01']])

    // Collapsible toggle
    const toggle = wrapper.find('[data-testid="copy-qc-diff-toggle"]')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('[data-testid="copy-qc-diff-body"]').isVisible()).toBe(false)
  })

  it('shows zero-drift fidelity confirmation when 0 rules flipped and 0 diff ops applied', () => {
    const wrapper = mount(CopyQcDiffSummaryCard, {
      props: {
        context: {
          cloneMode: 'deep_clone_diff',
          tablesCopiedCount: 28,
          rowsCopiedCount: 4935,
          diffReceipt: [],
          sourceResults: [
            { rule_id: 'LX0609-01-01-01', rule_name: '入院记录', status: 'compliant' },
            { rule_id: 'LX0609-02-01-01', rule_name: '首次病程', status: 'non_compliant' },
          ],
          copyResults: [
            { rule_id: 'LX0609-01-01-01', rule_name: '入院记录', status: 'compliant' },
            { rule_id: 'LX0609-02-01-01', rule_name: '首次病程', status: 'non_compliant' },
          ],
        },
      },
    })

    expect(wrapper.find('[data-testid="copy-qc-diff-op-badges"]').text()).toContain('零差量保真克隆')
    expect(wrapper.find('[data-testid="copy-qc-diff-flipped-count"]').text()).toBe('0')
    expect(wrapper.find('[data-testid="copy-qc-diff-zero-drift"]').text()).toContain(
      '全部 2 项核对规则结论与原病历完全一致，无漂移',
    )
  })

  it('still renders clone metadata and diff_receipt summary before source baseline results arrive', () => {
    const wrapper = mount(CopyQcDiffSummaryCard, {
      props: {
        context: {
          cloneMode: 'deep_clone_diff',
          tablesCopiedCount: 19,
          rowsCopiedCount: 330,
          diffReceipt: [
            {
              op: 'delete',
              table: 'surgery_record',
              document_title: '手术记录',
              affected_rows: 1,
            },
          ],
          sourceResults: null,
        },
      },
    })

    expect(wrapper.find('[data-testid="copy-qc-diff-kpi"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="copy-qc-diff-baseline-note"]').text()).toContain(
      '尚未加载原病历基线结果',
    )
    expect(wrapper.findAll('[data-testid="copy-qc-diff-receipt-item"]')).toHaveLength(1)
  })
})

describe('QCRecordResultComparisonDrawer opt-in copyDiffContext integration', () => {
  const focus = {
    visitId: 'CUSTOMER_VISIT_20261201',
    instituteId: 'CUSTOMER_TEST',
    patientId: 'CUSTOMER_PATIENT_20261201',
    recordId: 'rec-copy-1',
    label: '脱敏患者_0001',
  }

  const latestPayload: SingleRecordQcResultPayload = {
    schema_version: 'lx0609-single-record-result-v1',
    state: 'ready',
    reason_code: 'ok',
    record_ref: 'rec_copy_0001',
    job_id: 'job-copy-1',
    expected_rule_count: 2,
    result_rule_count: 2,
    is_complete: true,
    items: [
      {
        rule_id: 'LX0609-01-01-01',
        rule_name: '入院记录24小时内完成',
        status: 'non_compliant',
        conclusion: '超过24小时时限',
      },
      {
        rule_id: 'LX0609-02-01-01',
        rule_name: '首次病程8小时内完成',
        status: 'compliant',
        conclusion: '符合时限要求',
      },
    ],
  }

  beforeEach(() => {
    vi.clearAllMocks()
    mockGetLatestRecordResult.mockResolvedValue({
      success: true,
      data: latestPayload,
    })
  })

  it('does not render CopyQcDiffSummaryCard when copyDiffContext is omitted', async () => {
    const wrapper = mount(QCRecordResultComparisonDrawer, {
      props: {
        open: true,
        focus,
        loadJobMetadata: false,
      },
      global: {
        stubs: {
          ADrawer: DrawerStub,
          AResult: true,
          RecordViewCloseIcon: true,
          MedicalRecordContextBanner: true,
          QcDiagnosticExport: true,
          HospitalLoading: true,
          QCRecordCompareWorkbench: WorkbenchStub,
          EmrQcFloatingOverlay: true,
        },
      },
    })

    await flushPromises()
    expect(wrapper.find('[data-testid="copy-qc-diff-card"]').exists()).toBe(false)
  })

  it('renders CopyQcDiffSummaryCard with latestResult items and locates rule on click when copyDiffContext is provided', async () => {
    const wrapper = mount(QCRecordResultComparisonDrawer, {
      props: {
        open: true,
        focus,
        loadJobMetadata: false,
        copyDiffContext: {
          cloneMode: 'deep_clone_diff',
          tablesCopiedCount: 22,
          rowsCopiedCount: 512,
          diffReceipt: [
            {
              op: 'update',
              table: 'admission_record',
              document_title: '入院记录',
              patched_fields: ['record_time'],
              affected_rows: 1,
            },
          ],
          sourceResults: [
            {
              rule_id: 'LX0609-01-01-01',
              rule_name: '入院记录24小时内完成',
              status: 'compliant',
              conclusion: '原病历合规',
            },
            {
              rule_id: 'LX0609-02-01-01',
              rule_name: '首次病程8小时内完成',
              status: 'compliant',
              conclusion: '符合时限要求',
            },
          ],
        },
      },
      global: {
        stubs: {
          ADrawer: DrawerStub,
          AResult: true,
          RecordViewCloseIcon: true,
          MedicalRecordContextBanner: true,
          QcDiagnosticExport: true,
          HospitalLoading: true,
          QCRecordCompareWorkbench: WorkbenchStub,
          EmrQcFloatingOverlay: true,
        },
      },
    })

    await flushPromises()

    expect(wrapper.find('[data-testid="copy-qc-diff-card"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="copy-qc-diff-flipped-count"]').text()).toBe('1')
    expect(wrapper.find('[data-testid="copy-qc-diff-unchanged-count"]').text()).toBe('1')

    await wrapper.find('[data-testid="copy-qc-diff-flipped-row"]').trigger('click')
    expect(wrapper.emitted('select-rule')).toEqual([['LX0609-01-01-01']])
    expect(mockLocateRuleItem).toHaveBeenCalledTimes(1)
    expect(mockLocateRuleItem).toHaveBeenCalledWith(latestPayload.items[0])
  })

  it('targeted QC copy against full baseline only compares intersecting rules and surfaces uncompared count', () => {
    const sourceResults = [
      { rule_id: 'LX0609-04-02-01', rule_name: '手术记录24h', status: 'compliant' },
      { rule_id: 'LX0609-01-01-01', rule_name: '入院记录24h', status: 'compliant' },
      { rule_id: 'LX0609-02-01-01', rule_name: '首次病程8h', status: 'compliant' },
      { rule_id: 'LX0609-06-01-02', rule_name: 'CT/MRI检查前病程', status: 'not_applicable' },
      { rule_id: 'LX0609-08-01-02', rule_name: '出院带药核对', status: 'non_compliant' },
    ]
    const copyResults = [
      { rule_id: 'LX0609-04-02-01', rule_name: '手术记录24h', status: 'non_compliant' },
      { rule_id: 'LX0609-01-01-01', rule_name: '入院记录24h', status: 'compliant' },
    ]
    const diff = computeCopyQcDiff({ sourceResults, copyResults })
    expect(diff.totalCompared).toBe(2)
    expect(diff.unchangedCount).toBe(1)
    expect(diff.flippedRules).toHaveLength(1)
    expect(diff.flippedRules[0].ruleId).toBe('LX0609-04-02-01')
    expect(diff.uncomparedCount).toBe(3)
    expect(diff.uncomparedSourceOnlyCount).toBe(3)
    expect(diff.uncomparedCopyOnlyCount).toBe(0)

    const wrapper = mount(CopyQcDiffSummaryCard, {
      props: {
        context: {
          cloneMode: 'deep_clone_diff',
          tablesCopiedCount: 20,
          rowsCopiedCount: 300,
          diffReceipt: [],
          sourceResults,
          copyResults,
        },
      },
    })
    expect(wrapper.find('[data-testid="copy-qc-diff-flipped-count"]').text()).toBe('1')
    expect(wrapper.find('[data-testid="copy-qc-diff-total-count"]').text()).toBe('2')
    expect(wrapper.find('[data-testid="copy-qc-diff-total-sub"]').text()).toContain('未纳入本次对比 3')
  })
})
