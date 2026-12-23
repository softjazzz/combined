import { flushPromises, mount } from '@vue/test-utils'
import { reactive, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { DataPipelineConfiguration, IndependentSyncJob } from '@/api/dataPipelines'
import DataPipelineSettingsPanel from '@/views/workstation-v4/components/system-config/DataPipelineSettingsPanel.vue'
import SyncJobDetailDrawer from '@/views/workstation-v4/components/system-config/SyncJobDetailDrawer.vue'
import QcSyncAndRunControl from '@/views/workstation-v4/components/qc/QcSyncAndRunControl.vue'
import {
  extractLinkedQcJobInputFromBatchJob,
  presentIndependentSyncJob,
  resolveDataCompletenessStatus,
  resolveQcLinkageStatus,
  resolveSyncExecutionStatus,
  resolveSyncUnitStatus,
  SYNC_STATUS_UNIFIED_NOTE,
  ZERO_ROWS_CLINICAL_NOTE,
} from '@/views/workstation-v4/components/system-config/syncStatusPresentation'
import {
  syncJobStatusColor,
  syncJobStatusText,
} from '@/views/workstation-v4/customer-sample-validation/customerSampleValidationPresentation'
import { useCustomerSampleSyncPresentation } from '@/views/workstation-v4/customer-sample-validation/useCustomerSampleSyncPresentation'
import type {
  ManualSamplePool,
  ManualSamplePoolRecord,
  ManualSamplePoolSyncJob,
} from '@/views/workstation-v4/customer-sample-validation/types'

const pipelineApiMock = vi.hoisted(() => ({
  configuration: vi.fn(),
  save: vi.fn(),
  check: vi.fn(),
  jobs: vi.fn(),
  submit: vi.fn(),
  action: vi.fn(),
  detail: vi.fn(),
  schedules: vi.fn(),
  schedule: vi.fn(),
  saveDraft: vi.fn(),
}))

const syncApiMock = vi.hoisted(() => ({
  getDepartments: vi.fn(),
  getStatus: vi.fn(),
  triggerSync: vi.fn(),
}))

const batchJobMock = vi.hoisted(() => ({
  getSichuanWorkspaceBatchJob: vi.fn(),
}))

const authState = reactive({
  user: { id: 'admin-audit-01', email: 'sync-audit@example.invalid' },
  userRoles: ['admin', 'sync_admin'],
})

vi.mock('@/api/dataPipelines', () => ({ dataPipelinesApi: pipelineApiMock }))
vi.mock('@/api/sync', () => ({ syncApi: syncApiMock }))
vi.mock('@/services/sichuan-rule-workspace-service', () => ({
  getSichuanWorkspaceBatchJob: batchJobMock.getSichuanWorkspaceBatchJob,
}))
vi.mock('@/stores/auth', () => ({ useAuthStore: () => authState }))

const componentStubs = {
  'a-button': {
    props: ['disabled', 'loading'],
    template: '<button :disabled="disabled"><slot /></button>',
  },
  'a-alert': { props: ['message'], template: '<div role="alert">{{ message }}</div>' },
  'a-select': {
    props: ['value', 'options', 'disabled'],
    emits: ['update:value'],
    template: '<select multiple :disabled="disabled"></select>',
  },
  'a-date-picker': {
    props: ['value', 'disabled'],
    template: '<input :value="value" :disabled="disabled" />',
  },
  'a-drawer': {
    props: ['open', 'title'],
    emits: ['close'],
    template: '<div v-if="open" role="dialog" :aria-label="title"><slot /></div>',
  },
  'a-empty': { props: ['description'], template: '<p>{{ description }}</p>' },
}

function makeConfig(): DataPipelineConfiguration {
  return {
    settings: {
      version: 2,
      default_pipeline: 'independent_cdm',
      independent_enabled: true,
    },
    runtime: {
      control_configured: true,
      control_profile: 'accepted_manual',
      clinical_read_source: 'independent_cdm',
      cdm_url_configured: true,
      cdm_configuration_valid: true,
      read_scope: '已适配Bundle/LX0609；其他入口待验收',
      pdf_source: 'original_business_database',
      automatic_extraction: false,
      automatic_qc: false,
    },
  }
}

function makeJob(overrides: Partial<IndependentSyncJob> = {}): IndependentSyncJob {
  return {
    job_id: '11111111-2222-4333-8444-555555555501',
    status: 'succeeded',
    mode: 'replay',
    published: true,
    created_at: '2026-12-22T02:00:00+08:00',
    updated_at: '2026-12-22T02:18:40+08:00',
    cancel_requested: false,
    counts: {
      units_total: 40,
      units_completed: 40,
      units_limited: 0,
      units_failed: 0,
      fetched: 1280,
      written: 1280,
    },
    request: {
      start_date: '2026-12-21',
      end_date: '2026-12-21',
      interfaces: ['web.mr'],
      plan_version: 2,
    },
    ...overrides,
  }
}

describe('MEDQC-SYNC-STATUS-UI-FIX-01 永久回归测试（R1+R2：执行口径、正式质控字段与身份保护）', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    window.sessionStorage.clear()
    pipelineApiMock.configuration.mockResolvedValue(makeConfig())
    pipelineApiMock.jobs.mockResolvedValue([])
    pipelineApiMock.detail.mockResolvedValue(makeJob())
    syncApiMock.getDepartments.mockResolvedValue(['心内科', '骨科'])
    syncApiMock.getStatus.mockResolvedValue({ pg_sync: { is_running: false } })
  })

  describe('P0-1：同步执行状态与补充说明严格一致（含 5 项 Codex 复审反例与统计矛盾保护）', () => {
    it('反例1：queued 0/40 不得出现“执行成功”或执行进度 0%', () => {
      const view = resolveSyncExecutionStatus({
        status: 'queued',
        counts: { units_total: 40, units_completed: 0, written: 0 },
      })
      expect(view.label).toBe('排队中')
      expect(view.tone).toBe('neutral')
      expect(view.unitSummaryText).toContain('已完成单元 0 / 40')
      expect(view.unitSummaryText).not.toContain('执行成功')
      expect(view.progressText).toBe('')
    })

    it('反例2：running 12/40 显示已完成单元 12 / 40 与执行进度 30%，不出现“执行成功”', () => {
      const view = resolveSyncExecutionStatus({
        status: 'running',
        counts: { units_total: 40, units_completed: 12, written: 120 },
      })
      expect(view.label).toBe('执行中')
      expect(view.tone).toBe('info')
      expect(view.progressPercent).toBe(30)
      expect(view.unitSummaryText).toContain('已完成单元 12 / 40 · 执行进度 30%')
      expect(view.unitSummaryText).not.toContain('执行成功')
      expect(view.progressText).toContain('不表示数据完整率')
    })

    it('反例3：failed 0/40 及 failed 部分成功（12/40、失败1个）绝不出现“执行成功”', () => {
      const failedZero = resolveSyncExecutionStatus({
        status: 'failed',
        counts: { units_total: 40, units_completed: 0, units_failed: 1, written: 0 },
      })
      expect(failedZero.label).toBe('执行失败')
      expect(failedZero.tone).toBe('danger')
      expect(failedZero.unitSummaryText).toContain('已完成单元 0 / 40')
      expect(failedZero.unitSummaryText).toContain('失败单元 1 个')
      expect(failedZero.unitSummaryText).not.toContain('执行成功')

      const failedPartial = resolveSyncExecutionStatus({
        status: 'failed',
        counts: { units_total: 40, units_completed: 12, units_failed: 1, written: 200 },
      })
      expect(failedPartial.label).toBe('执行失败')
      expect(failedPartial.unitSummaryText).toContain('已完成单元 12 / 40 · 失败单元 1 个')
      expect(failedPartial.unitSummaryText).not.toContain('执行成功')
    })

    it('反例4：未知状态 0/40 显示状态未知与执行状态待确认，绝不出现“执行成功”', () => {
      const unknown = resolveSyncExecutionStatus({
        status: 'mystery_backend_state',
        counts: { units_total: 40, units_completed: 0 },
      })
      expect(unknown.label).toBe('状态未知（mystery_backend_state）')
      expect(unknown.tone).toBe('neutral')
      expect(unknown.isConfirmedSuccess).toBe(false)
      expect(unknown.unitSummaryText).toContain('执行状态待确认')
      expect(unknown.unitSummaryText).not.toContain('执行成功')
      expect(unknown.progressText).toBe('')
    })

    it('反例5：succeeded 40/40 但 stale=true 时主状态与补充说明均不得保留“执行成功”', () => {
      const stale = resolveSyncExecutionStatus({
        status: 'succeeded',
        counts: { units_total: 40, units_completed: 40, written: 1280 },
        stale: true,
      })
      expect(stale.label).toBe('状态未确认（上次刷新失败）')
      expect(stale.tone).toBe('neutral')
      expect(stale.isConfirmedSuccess).toBe(false)
      expect(stale.unitSummaryText).toContain('上次刷新失败，当前状态待确认')
      expect(stale.unitSummaryText).not.toContain('执行成功')
      expect(stale.progressText).toBe('')
    })

    it('日期单元不误称为业务接口：80个抽取/发布单元仅称单元，且 units_completed 含受限时绝不重复累加', () => {
      const limitedCountsOnly = resolveSyncExecutionStatus({
        status: 'completed_with_source_limitations',
        // 后端 UNIT_DONE 包含 succeeded + source_limited，故 80/80 中已含 2 个受限单元
        counts: { units_total: 80, units_completed: 80, units_limited: 2, units_failed: 0, written: 900 },
      })
      expect(limitedCountsOnly.label).toBe('执行完成（来源受限）')
      expect(limitedCountsOnly.unitSummaryText).not.toContain('业务接口')
      expect(limitedCountsOnly.unitSummaryText).not.toContain('接口/单元')
      expect(limitedCountsOnly.unitSummaryText).toContain('已完成单元 80 / 80 · 来源受限 2 个')
      expect(limitedCountsOnly.hasCountContradiction).toBe(false)

      const limitedWithUnits = resolveSyncExecutionStatus({
        status: 'completed_with_source_limitations',
        counts: { units_total: 2, units_completed: 2, units_limited: 1, written: 10 },
        units: [
          { unit_id: 'u1', phase: 'extract', status: 'succeeded', error: {} },
          { unit_id: 'u2', phase: 'extract', status: 'source_limited', error: {} },
        ],
      })
      expect(limitedWithUnits.unitSummaryText).toContain('1 个单元成功 · 1 个单元来源受限（共 2 个单元）')
    })

    it('统计口径矛盾保护：units_completed > units_total 或 succeeded 但未完成/有失败时保守降级为执行状态待确认', () => {
      const overflow = resolveSyncExecutionStatus({
        status: 'running',
        counts: { units_total: 40, units_completed: 45 },
      })
      expect(overflow.label).toBe('执行状态待确认')
      expect(overflow.tone).toBe('warning')
      expect(overflow.hasCountContradiction).toBe(true)
      expect(overflow.progressPercent).toBeNull()

      const fakeSuccessIncomplete = resolveSyncExecutionStatus({
        status: 'succeeded',
        counts: { units_total: 40, units_completed: 38, units_failed: 0 },
      })
      expect(fakeSuccessIncomplete.label).toBe('执行状态待确认')
      expect(fakeSuccessIncomplete.isConfirmedSuccess).toBe(false)
      expect(fakeSuccessIncomplete.tone).toBe('warning')

      const fakeSuccessFailed = resolveSyncExecutionStatus({
        status: 'succeeded',
        counts: { units_total: 40, units_completed: 39, units_failed: 1 },
      })
      expect(fakeSuccessFailed.label).toBe('执行状态待确认')
      expect(fakeSuccessFailed.isConfirmedSuccess).toBe(false)
    })

    it('recovery_required 12/40 与 cancelled 准确表达，不出现执行成功', () => {
      const recovery = resolveSyncExecutionStatus({
        status: 'recovery_required',
        counts: { units_total: 40, units_completed: 12, units_failed: 2, written: 100 },
      })
      expect(recovery.label).toBe('等待恢复')
      expect(recovery.tone).toBe('warning')
      expect(recovery.unitSummaryText).toContain('已完成单元 12 / 40 · 等待恢复（失败单元 2 个）')
      expect(recovery.unitSummaryText).not.toContain('执行成功')

      const cancelled = resolveSyncExecutionStatus({
        status: 'cancelled',
        counts: { units_total: 40, units_completed: 5, written: 0 },
      })
      expect(cancelled.label).toBe('已取消')
      expect(cancelled.unitSummaryText).toContain('已完成单元 5 / 40 · 已取消')
    })
  })

  describe('同步执行与数据完整性核心证据边界（场景 1~15）', () => {
    it('40/40 执行成功保持完整性尚未核验且不出现误导文案', () => {
      const view = presentIndependentSyncJob(makeJob())
      expect(view.execution.label).toBe('执行成功')
      expect(view.execution.tone).toBe('success')
      expect(view.execution.progressPercent).toBe(100)
      expect(view.execution.unitSummaryText).toContain('40/40 个单元执行成功')
      expect(view.execution.progressText).toContain('不表示数据完整率')
      expect(view.completeness.code).toBe('unverified')
      expect(view.completeness.label).toBe('完整性尚未核验')
      expect(view.completeness.compactLabel).toBe('尚未核验')
      expect(view.completeness.tone).toBe('neutral')
      expect(view.qc.label).toBe('本次同步不联动质控')
    })

    it('抽取写入一致、抽取0条、存在发布回执、缺证明字段、权限不足均严守完整性边界', () => {
      const equalRows = presentIndependentSyncJob(
        makeJob({ counts: { units_total: 10, units_completed: 10, fetched: 500, written: 500 } }),
      )
      expect(equalRows.completeness.code).toBe('unverified')

      const zeroRows = presentIndependentSyncJob(
        makeJob({ counts: { units_total: 40, units_completed: 40, fetched: 0, written: 0 } }),
      )
      expect(zeroRows.completeness.code).toBe('unverified')
      expect(zeroRows.zeroRowsNote).toBe(ZERO_ROWS_CLINICAL_NOTE)

      const receiptOnly = resolveDataCompletenessStatus({
        executionStatus: 'succeeded',
        publishReceiptPresent: true,
        coverageProof: null,
      })
      expect(receiptOnly.code).toBe('unverified')
      expect(receiptOnly.detail).toContain('发布回执存在')

      const gap = resolveDataCompletenessStatus({
        executionStatus: 'succeeded',
        coverageProof: {
          status: 'gap_detected',
          scopeMatches: true,
          gapCount: 2,
          gapReasons: ['会诊记录缺失'],
        },
      })
      expect(gap.code).toBe('gap_detected')
      expect(gap.label).toBe('已发现数据缺口')

      const outOfScopeGap = resolveDataCompletenessStatus({
        executionStatus: 'succeeded',
        coverageProof: { status: 'gap_detected', scopeMatches: false, gapCount: 2 },
      })
      expect(outOfScopeGap.code).toBe('unverified')

      const validProof = resolveDataCompletenessStatus({
        executionStatus: 'succeeded',
        coverageProof: {
          status: 'verified',
          verified: true,
          scopeMatches: true,
          proofId: 'proof-001',
          evidenceSource: 'sync_coverage_proof_v1',
        },
      })
      expect(validProof.code).toBe('verified')
      expect(validProof.tone).toBe('success')

      const restricted = resolveDataCompletenessStatus({
        executionStatus: 'succeeded',
        permissionRestricted: true,
      })
      expect(restricted.code).toBe('verification_limited')
      expect(restricted.label).toBe('核验受限')
    })

    it('未知同步状态在单元函数与样本同步展示中均返回状态未知', () => {
      expect(resolveSyncUnitStatus('').label).toBe('状态未知')
      expect(syncJobStatusText('mystery_state')).toBe('状态未知')
      expect(syncJobStatusColor('mystery_state')).toBe('default')

      const sampleJob = ref<ManualSamplePoolSyncJob | undefined>({
        id: 'sample-unknown-1',
        status: 'mystery_state',
        summary: {},
      } as unknown as ManualSamplePoolSyncJob)
      const presentation = useCustomerSampleSyncPresentation({
        syncJobDetail: sampleJob,
        dismissedSyncJobId: ref(''),
        selectedPool: ref<ManualSamplePool | undefined>(undefined),
        records: ref<ManualSamplePoolRecord[]>([]),
        isRecordSyncedForValidation: () => false,
        isSyncJobRunning: () => false,
      })
      expect(presentation.syncCustomerStepText.value).toBe('状态未知')
      expect(presentation.syncStatusBar.value.title).toBe('状态未知')
    })
  })

  describe('P0-2：正式后端质控统计字段、粒度与防重叠保护（场景 A~J）', () => {
    it('场景A：completed，仅存在正式 data_quality_gap_count=2（无旧 data_gap_count）', () => {
      const input = extractLinkedQcJobInputFromBatchJob({
        id: 'qc-a',
        status: 'completed',
        summary: {
          total_records: 5,
          data_quality_gap_count: 2,
          technical_error_internal_count: 0,
          confirmed_defect_count: 0,
        },
      })
      const view = resolveQcLinkageStatus({ mode: 'linked_qc', linkedJob: input })
      expect(view.code).toBe('results_with_data_gap')
      expect(view.label).toBe('已出结果（存在待核实）')
      expect(view.tone).toBe('warning')
      expect(view.metricsText).toContain('待核实 2 项')
    })

    it('场景B：completed，仅存在正式 technical_error_internal_count>0（无旧 technical_failure_count）', () => {
      const input = extractLinkedQcJobInputFromBatchJob({
        id: 'qc-b',
        status: 'completed',
        summary: {
          total_records: 5,
          technical_error_internal_count: 3,
          data_quality_gap_count: 0,
        },
      })
      const view = resolveQcLinkageStatus({ mode: 'linked_qc', linkedJob: input })
      expect(view.code).toBe('partial_failed')
      expect(view.label).toBe('部分执行失败')
      expect(view.tone).toBe('danger')
      expect(view.metricsText).toContain('技术失败 3 项')
      expect(view.metricsText).not.toContain('待核实 3 项')
    })

    it('场景C：completed，confirmed_defect_count>0 不得误判为全部合规', () => {
      const input = extractLinkedQcJobInputFromBatchJob({
        id: 'qc-c',
        status: 'completed',
        summary: {
          total_records: 8,
          confirmed_defect_count: 5,
          data_quality_gap_count: 0,
          technical_error_internal_count: 0,
        },
      })
      const view = resolveQcLinkageStatus({ mode: 'linked_qc', linkedJob: input })
      expect(view.code).toBe('results_ready')
      expect(view.label).toBe('已出结果')
      expect(view.tone).toBe('warning')
      expect(view.metricsText).toContain('已发现不合规 5 项')
    })

    it('场景D：同时存在待核实、技术失败、不适用及不合规时四项均独立保留', () => {
      const input = extractLinkedQcJobInputFromBatchJob({
        id: 'qc-d',
        status: 'completed',
        summary: {
          total_records: 10,
          rule_count: 52,
          completed_rule_count: 520,
          display_status_counts: {
            compliant: 300,
            confirmed_defect: 6,
            data_quality_gap: 120,
            technical_error_internal: 4,
            not_applicable: 90,
          },
        },
      })
      const view = resolveQcLinkageStatus({ mode: 'linked_qc', linkedJob: input })
      expect(view.code).toBe('partial_failed')
      expect(view.label).toBe('部分执行失败（且存在待核实）')
      expect(view.metricsText).toContain('合规 300 项')
      expect(view.metricsText).toContain('已发现不合规 6 项')
      expect(view.metricsText).toContain('待核实 120 项')
      expect(view.metricsText).toContain('技术失败 4 项')
      expect(view.metricsText).toContain('不适用 90 项')
    })

    it('场景E：仅存在 display_status_counts 时正确提取各项统计且总执行项数等于分桶之和', () => {
      const input = extractLinkedQcJobInputFromBatchJob({
        id: 'qc-e',
        status: 'completed',
        summary: {
          display_status_counts: {
            compliant: 20,
            confirmed_defect: 2,
            data_quality_gap: 5,
            not_applicable: 3,
          },
        },
      })
      expect(input.executedRuleItemCount).toBe(30)
      expect(input.dataGapItemCount).toBe(5)
      expect(input.nonCompliantItemCount).toBe(2)
      expect(input.notApplicableItemCount).toBe(3)
      const view = resolveQcLinkageStatus({ mode: 'linked_qc', linkedJob: input })
      expect(view.label).toBe('已出结果（存在待核实）')
    })

    it('场景F：仅存在历史版本统计字段时兼容解析，且不把 uncertain_count 当作 data_gap', () => {
      const input = extractLinkedQcJobInputFromBatchJob({
        id: 'qc-f',
        status: 'completed',
        summary: {
          total_records: 4,
          non_compliant_count: 3,
          data_gap_count: 2,
          technical_failure_count: 0,
          not_applicable_count: 5,
          uncertain_count: 9,
        },
      })
      expect(input.dataGapItemCount).toBe(2)
      expect(input.reviewCandidateItemCount).toBe(9)
      const view = resolveQcLinkageStatus({ mode: 'linked_qc', linkedJob: input })
      expect(view.metricsText).toContain('待核实 2 项')
      expect(view.metricsText).toContain('待复核 9 项')
      expect(view.metricsText).not.toContain('待核实 11 项')
    })

    it('场景G：completed 但无任何可靠项级统计字段时不得显示绿色正常，缺失字段绝不补 0', () => {
      const input = extractLinkedQcJobInputFromBatchJob({
        id: 'qc-g',
        status: 'completed',
      })
      expect(input.dataGapItemCount).toBeNull()
      expect(input.technicalFailureItemCount).toBeNull()
      expect(input.nonCompliantItemCount).toBeNull()
      const view = resolveQcLinkageStatus({ mode: 'linked_qc', linkedJob: input })
      expect(view.code).toBe('results_ready')
      expect(view.label).toBe('已出结果')
      expect(view.tone).toBe('info')
      expect(view.tone).not.toBe('success')
      expect(view.metricsText).toBe('')
    })

    it('场景H：2份问题病历含7项不合规规则不得显示为2项不合规；病历份数与规则条数/规则项数严格隔离', () => {
      const input = extractLinkedQcJobInputFromBatchJob({
        id: 'qc-h',
        status: 'completed',
        total_records: 10,
        issue_records: 2,
        compliant_records: 8,
        rule_count: 52,
        summary: {
          total_records: 10,
          issue_records: 2,
          compliant_records: 8,
          rule_count: 52,
          completed_rule_count: 520,
          postprocess_summary: { confirmed_defect_count: 7 },
          confirmed_defect_count: 7,
          data_quality_gap_count: 0,
          technical_error_internal_count: 0,
          needs_review_count: 4,
        },
      })
      expect(input.issueRecordCount).toBe(2)
      expect(input.nonCompliantItemCount).toBe(7)
      expect(input.compliantItemCount).toBeNull() // 绝不用 compliant_records=8 冒充合规规则项数
      expect(input.ruleDefinitionCount).toBe(52)
      expect(input.executedRuleItemCount).toBe(520) // 绝不用 rule_count=52 冒充已执行规则项数
      const view = resolveQcLinkageStatus({ mode: 'linked_qc', linkedJob: input })
      expect(view.metricsText).toContain('问题病历 2 份')
      expect(view.metricsText).toContain('配置规则 52 条')
      expect(view.metricsText).toContain('已执行规则项 520 项')
      expect(view.metricsText).toContain('已发现不合规 7 项')
      expect(view.metricsText).not.toContain('已发现不合规 2 项')
      expect(view.metricsText).not.toContain('合规 8 项')
      // needs_review_count=4 不得累加到 data_quality_gap_count=0
      expect(view.metricsText).toContain('待核实 0 项')
      expect(view.metricsText).toContain('待复核 4 项')

      // 无后处理摘要时，summary.confirmed_defect_count 若仅为后端回退的 issue_records 份数，不得当作不合规项数
      const fallbackOnly = extractLinkedQcJobInputFromBatchJob({
        id: 'qc-h2',
        status: 'completed',
        total_records: 10,
        issue_records: 2,
        summary: {
          issue_records: 2,
          postprocess_summary: {},
          confirmed_defect_count: 2,
        },
      })
      expect(fallbackOnly.issueRecordCount).toBe(2)
      expect(fallbackOnly.nonCompliantItemCount).toBeNull()
    })

    it('场景I：同时存在新旧统计字段时按优先级互斥取值，避免重复统计', () => {
      const input = extractLinkedQcJobInputFromBatchJob({
        id: 'qc-i',
        status: 'completed',
        summary: {
          display_status_counts: {
            confirmed_defect: 6,
            data_quality_gap: 11,
            technical_error_internal: 2,
            not_applicable: 15,
          },
          confirmed_defect_count: 6,
          non_compliant_count: 6,
          data_quality_gap_count: 11,
          data_gap_count: 11,
          technical_error_internal_count: 2,
          technical_failure_count: 2,
          not_applicable_count: 15,
        },
      })
      expect(input.nonCompliantItemCount).toBe(6)
      expect(input.dataGapItemCount).toBe(11)
      expect(input.technicalFailureItemCount).toBe(2)
      expect(input.notApplicableItemCount).toBe(15)
    })

    it('场景J：30例×52规则=1560项等价正式后端响应（合规351/不合规18/不适用441/待核实747/技术失败3）', () => {
      const realShapedBatchJob = {
        id: 'qc-30x52-real-shape',
        rule_code: 'LX0609',
        status: 'completed',
        total_records: 30,
        issue_records: 12,
        compliant_records: 0,
        failed_count: 3,
        rule_count: 52,
        summary: {
          total_records: 30,
          issue_records: 12,
          compliant_records: 0,
          failed_record_count: 0,
          failed_count: 3,
          rule_count: 52,
          customer_rule_count: 52,
          completed_rule_count: 1560,
          failed_rule_count: 3,
          confirmed_issue_count: 18,
          confirmed_defect_count: 18,
          data_quality_gap_count: 747,
          technical_error_internal_count: 3,
          needs_review_count: 0,
          qc_review_candidate_count: 0,
          postprocess_summary: {
            total: 1560,
            confirmed_defect_count: 18,
            data_quality_gap_count: 747,
            technical_error_internal_count: 3,
            display_status_counts: {
              compliant: 351,
              confirmed_defect: 18,
              not_applicable: 441,
              data_quality_gap: 747,
              technical_error_internal: 3,
            },
          },
          display_status_counts: {
            compliant: 351,
            confirmed_defect: 18,
            not_applicable: 441,
            data_quality_gap: 747,
            technical_error_internal: 3,
          },
        },
      }
      const input = extractLinkedQcJobInputFromBatchJob(realShapedBatchJob)
      const view = resolveQcLinkageStatus({ mode: 'linked_qc', linkedJob: input })
      expect(view.code).toBe('partial_failed')
      expect(view.label).toBe('部分执行失败（且存在待核实）')
      expect(view.tone).toBe('danger')
      expect(view.metrics).toMatchObject({
        totalRecords: 30,
        issueRecordCount: 12,
        failedRecordCount: 0,
        ruleDefinitionCount: 52,
        executedRuleItemCount: 1560,
        compliantItemCount: 351,
        nonCompliantItemCount: 18,
        dataGapItemCount: 747,
        technicalFailureItemCount: 3,
        notApplicableItemCount: 441,
      })
      expect(view.metricsText).toContain('纳入病历 30 份')
      expect(view.metricsText).toContain('问题病历 12 份')
      expect(view.metricsText).toContain('配置规则 52 条')
      expect(view.metricsText).toContain('已执行规则项 1560 项')
      expect(view.metricsText).toContain('合规 351 项')
      expect(view.metricsText).toContain('已发现不合规 18 项')
      expect(view.metricsText).toContain('待核实 747 项')
      expect(view.metricsText).toContain('技术失败 3 项')
      expect(view.metricsText).toContain('不适用 441 项')
    })
  })

  describe('P1：异常响应、跨任务身份、竞态与文案解耦保护', () => {
    it('P1-1/2：triggerSync 返回空对象或缺少明确成功/失败标志时显示状态未知（既不误判执行成功，也不覆盖为确定执行失败）', async () => {
      syncApiMock.triggerSync.mockResolvedValueOnce({} as unknown as Record<string, unknown>)
      const wrapper = mount(QcSyncAndRunControl, {
        props: { carePhase: 'inpatient', department: '心内科' },
      })
      await wrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
      await wrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
      await flushPromises()

      const syncBadge = wrapper.get('[data-testid="sync-and-qc-dim-sync"]')
      expect(syncBadge.text()).toBe('状态未知')
      expect(syncBadge.classes()).not.toContain('mq-status--success')
      expect(syncBadge.classes()).not.toContain('mq-status--danger')
      expect(wrapper.get('[data-testid="sync-and-qc-dim-completeness"]').text()).toBe('尚未核验')
      wrapper.unmount()

      // 明确 success===false 时才显示确定的“执行失败”
      syncApiMock.triggerSync.mockResolvedValueOnce({
        success: false,
        error: '源库连接被拒绝',
      })
      const failedWrapper = mount(QcSyncAndRunControl, {
        props: { carePhase: 'inpatient', department: '心内科' },
      })
      await failedWrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
      await failedWrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
      await flushPromises()

      const failedBadge = failedWrapper.get('[data-testid="sync-and-qc-dim-sync"]')
      expect(failedBadge.text()).toBe('执行失败')
      expect(failedBadge.classes()).toContain('mq-status--danger')
      failedWrapper.unmount()

      // null / 非法响应与缺少 success 字段：均显示中性“状态未知”
      for (const malformed of [null, { message: 'missing success flag' }]) {
        syncApiMock.triggerSync.mockResolvedValueOnce(malformed as unknown as Record<string, unknown>)
        const malformedWrapper = mount(QcSyncAndRunControl, {
          props: { carePhase: 'inpatient', department: '心内科' },
        })
        await malformedWrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
        await malformedWrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
        await flushPromises()
        const badge = malformedWrapper.get('[data-testid="sync-and-qc-dim-sync"]')
        expect(badge.text()).toBe('状态未知')
        expect(badge.classes()).not.toContain('mq-status--danger')
        expect(badge.classes()).not.toContain('mq-status--success')
        malformedWrapper.unmount()
      }

      // 网络中断/连接异常（无服务端业务失败回执）：显示中性“状态未知”，不误判“执行失败”且不自动重复触发同步
      const networkErr = Object.assign(new Error('Network Error'), { code: 'ERR_NETWORK' })
      syncApiMock.triggerSync.mockRejectedValueOnce(networkErr)
      const callsBeforeNetErr = syncApiMock.triggerSync.mock.calls.length
      const netWrapper = mount(QcSyncAndRunControl, {
        props: { carePhase: 'inpatient', department: '心内科' },
      })
      await netWrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
      await netWrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
      await flushPromises()
      const netBadge = netWrapper.get('[data-testid="sync-and-qc-dim-sync"]')
      expect(netBadge.text()).toBe('状态未知')
      expect(netBadge.classes()).not.toContain('mq-status--danger')
      expect(netBadge.classes()).not.toContain('mq-status--success')
      expect(netWrapper.text()).toContain('当前同步状态未确认')
      expect(syncApiMock.triggerSync.mock.calls.length).toBe(callsBeforeNetErr + 1)
      netWrapper.unmount()

      // 服务端 HTTP 4xx/业务失败回执：显示确定的“执行失败”
      const serverRejectErr = {
        message: '参数校验失败',
        response: { status: 400, data: { success: false, error: '科室参数无效' } },
      }
      syncApiMock.triggerSync.mockRejectedValueOnce(serverRejectErr)
      const rejectWrapper = mount(QcSyncAndRunControl, {
        props: { carePhase: 'inpatient', department: '心内科' },
      })
      await rejectWrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
      await rejectWrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
      await flushPromises()
      const rejectBadge = rejectWrapper.get('[data-testid="sync-and-qc-dim-sync"]')
      expect(rejectBadge.text()).toBe('执行失败')
      expect(rejectBadge.classes()).toContain('mq-status--danger')
      rejectWrapper.unmount()
    })

    it('P1-2b：请求超时转入后台状态轮询（执行中），不提前显示成功或失败；同步成功后质控轮询异常保留同步执行成功', async () => {
      vi.useFakeTimers()
      try {
        // 1) 请求超时：保持执行中，不误判成功或失败
        syncApiMock.triggerSync.mockRejectedValueOnce({
          code: 'ECONNABORTED',
          message: 'timeout of 30000ms exceeded',
        })
        syncApiMock.getStatus.mockResolvedValueOnce({ pg_sync: { is_running: true } })
        const timeoutWrapper = mount(QcSyncAndRunControl, {
          props: { carePhase: 'inpatient', department: '心内科' },
        })
        await timeoutWrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
        await timeoutWrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
        await flushPromises()
        expect(timeoutWrapper.get('[data-testid="sync-and-qc-dim-sync"]').text()).toBe('执行中')
        timeoutWrapper.unmount()
        window.sessionStorage.clear()

        // 2) 同步已明确成功，后续质控轮询连续失败：保留同步“执行成功”，质控显示“质控状态未知”
        syncApiMock.triggerSync.mockResolvedValueOnce({
          success: true,
          auto_qc: {
            status: 'queued',
            scene: 'running',
            eligible_records: 2,
            queued_records: 2,
            job_id: 'qc-job-poll-err',
          },
        })
        batchJobMock.getSichuanWorkspaceBatchJob
          .mockRejectedValueOnce(new Error('503'))
          .mockRejectedValueOnce(new Error('503'))
          .mockRejectedValueOnce(new Error('503'))
        const pollErrWrapper = mount(QcSyncAndRunControl, {
          props: { carePhase: 'inpatient', department: '心内科' },
        })
        await pollErrWrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
        await pollErrWrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
        await flushPromises()
        await vi.advanceTimersByTimeAsync(3000)
        await flushPromises()
        await vi.advanceTimersByTimeAsync(3000)
        await flushPromises()

        expect(pollErrWrapper.get('[data-testid="sync-and-qc-dim-sync"]').text()).toBe('执行成功')
        expect(pollErrWrapper.get('[data-testid="sync-and-qc-dim-qc"]').text()).toBe('质控状态未知')
        pollErrWrapper.unmount()
      } finally {
        vi.useRealTimers()
      }
    })

    it('P1-3：轮询质控任务返回了其他任务 ID 时拒绝混用，不把任务B的结果展示给任务A', async () => {
      syncApiMock.triggerSync.mockResolvedValueOnce({
        success: true,
        auto_qc: {
          status: 'queued',
          scene: 'running',
          eligible_records: 5,
          queued_records: 5,
          job_id: 'qc-job-A',
        },
      })
      batchJobMock.getSichuanWorkspaceBatchJob.mockResolvedValue({
        success: true,
        data: {
          id: 'qc-job-B-mismatch',
          status: 'completed',
          summary: {
            total_records: 5,
            display_status_counts: { compliant: 260, confirmed_defect: 0, data_quality_gap: 0, technical_error_internal: 0 },
          },
        },
      })
      const wrapper = mount(QcSyncAndRunControl, {
        props: { carePhase: 'inpatient', department: '心内科' },
      })
      await wrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
      await wrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
      await flushPromises()

      expect(wrapper.emitted('completed')).toBeUndefined()
      expect(wrapper.get('[data-testid="sync-and-qc-dim-qc"]').text()).not.toBe('已出结果')
      expect(wrapper.text()).not.toContain('合规 260 项')
      wrapper.unmount()
    })

    it('P1-4：切换场景后旧任务的迟到响应不得覆盖新状态', async () => {
      let resolveOldJob: ((value: unknown) => void) | undefined
      syncApiMock.triggerSync.mockResolvedValueOnce({
        success: true,
        auto_qc: {
          status: 'queued',
          scene: 'running',
          eligible_records: 3,
          queued_records: 3,
          job_id: 'qc-job-old',
        },
      })
      batchJobMock.getSichuanWorkspaceBatchJob.mockImplementationOnce(
        () => new Promise((resolve) => { resolveOldJob = resolve }),
      )
      const wrapper = mount(QcSyncAndRunControl, {
        props: { carePhase: 'inpatient', department: '心内科' },
      })
      await wrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
      await wrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
      await flushPromises()

      // 切换场景后旧请求才返回
      await wrapper.setProps({ carePhase: 'discharged' })
      await flushPromises()
      resolveOldJob?.({
        success: true,
        data: {
          id: 'qc-job-old',
          status: 'completed',
          summary: { data_quality_gap_count: 99 },
        },
      })
      await flushPromises()

      expect(wrapper.emitted('completed')).toBeUndefined()
      expect(wrapper.find('[data-testid="sync-and-qc-dimensions"]').exists()).toBe(false)
      wrapper.unmount()
    })

    it('P1-5：同步成功且质控带正式 data_quality_gap_count 字段时在联动弹窗清晰展示待核实与技术失败', async () => {
      syncApiMock.triggerSync.mockResolvedValueOnce({
        success: true,
        auto_qc: {
          status: 'queued',
          scene: 'final',
          eligible_records: 30,
          queued_records: 30,
          job_id: 'qc-job-formal-1',
        },
      })
      batchJobMock.getSichuanWorkspaceBatchJob.mockResolvedValueOnce({
        success: true,
        data: {
          id: 'qc-job-formal-1',
          status: 'completed',
          total_records: 30,
          rule_count: 52,
          summary: {
            total_records: 30,
            rule_count: 52,
            completed_rule_count: 1560,
            display_status_counts: {
              compliant: 351,
              confirmed_defect: 18,
              not_applicable: 441,
              data_quality_gap: 747,
              technical_error_internal: 3,
            },
          },
        },
      })
      const wrapper = mount(QcSyncAndRunControl, {
        props: {
          carePhase: 'discharged',
          department: '心内科',
          startDate: '2026-12-15',
          endDate: '2026-12-21',
        },
      })
      await wrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
      await wrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
      await flushPromises()

      expect(wrapper.get('[data-testid="sync-and-qc-dim-sync"]').text()).toBe('执行成功')
      expect(wrapper.get('[data-testid="sync-and-qc-dim-completeness"]').text()).toBe('尚未核验')
      expect(wrapper.get('[data-testid="sync-and-qc-dim-qc"]').text()).toBe('部分执行失败（且存在待核实）')
      const metricsText = wrapper.get('[data-testid="sync-and-qc-dim-qc-metrics"]').text()
      expect(metricsText).toContain('待核实 747 项')
      expect(metricsText).toContain('技术失败 3 项')
      expect(metricsText).toContain('不适用 441 项')
      wrapper.unmount()
    })

    it('P1-6：useCustomerSampleSyncPresentation 通过显式 kind/canRetry 字段而非标题前缀控制警示态与重试能力', () => {
      const noRowsJob = ref<ManualSamplePoolSyncJob | undefined>({
        id: 'sample-no-upsert',
        status: 'completed',
        summary: {
          eligible_visits: 5,
          total_rows_upserted: 0,
          progress: { total_candidates: 5, eligible_visits: 5, total_rows_upserted: 0 },
        },
      } as unknown as ManualSamplePoolSyncJob)
      const p1 = useCustomerSampleSyncPresentation({
        syncJobDetail: noRowsJob,
        dismissedSyncJobId: ref(''),
        selectedPool: ref<ManualSamplePool | undefined>(undefined),
        records: ref<ManualSamplePoolRecord[]>([]),
        isRecordSyncedForValidation: () => false,
        isSyncJobRunning: () => false,
      })
      expect(p1.syncResultNotice.value?.kind).toBe('info')
      expect(p1.syncResultNotice.value?.canRetry).toBe(false)
      expect(p1.syncStatusBar.value.canRetry).toBe(false)

      const noEligibleJob = ref<ManualSamplePoolSyncJob | undefined>({
        id: 'sample-no-eligible',
        status: 'completed',
        summary: {
          eligible_visits: 0,
          progress: { total_candidates: 5, eligible_visits: 0 },
        },
      } as unknown as ManualSamplePoolSyncJob)
      const p2 = useCustomerSampleSyncPresentation({
        syncJobDetail: noEligibleJob,
        dismissedSyncJobId: ref(''),
        selectedPool: ref<ManualSamplePool | undefined>(undefined),
        records: ref<ManualSamplePoolRecord[]>([]),
        isRecordSyncedForValidation: () => false,
        isSyncJobRunning: () => false,
      })
      expect(p2.syncResultNotice.value?.kind).toBe('warning')
      expect(p2.syncResultNotice.value?.canRetry).toBe(true)
      expect(p2.syncStatusBar.value.canRetry).toBe(true)
    })
  })

  describe('组件交互、历史兼容、刷新失败不保留成功态与边界不变量', () => {
    it('多任务切换不串用、历史缺字段任务兼容、接口失败不保留上一次执行成功', async () => {
      const jobA = makeJob({
        job_id: 'aaaaaaaa-1111-4222-8333-444444444401',
        status: 'succeeded',
        counts: { units_total: 40, units_completed: 40, written: 400 },
      })
      const jobB = makeJob({
        job_id: 'bbbbbbbb-1111-4222-8333-444444444402',
        status: 'failed',
        error: { code: 'source_timeout' },
        counts: { units_total: 40, units_completed: 12, units_failed: 2, written: 120 },
      })
      pipelineApiMock.detail.mockResolvedValueOnce(jobA).mockResolvedValueOnce(jobB)
      const drawer = mount(SyncJobDetailDrawer, {
        props: { jobId: jobA.job_id, canRetry: true },
        global: { stubs: componentStubs },
      })
      await flushPromises()
      expect(drawer.get('[data-testid="sync-detail-execution-status"]').text()).toBe('执行成功')

      await drawer.setProps({ jobId: jobB.job_id })
      await flushPromises()
      expect(drawer.get('[data-testid="sync-detail-execution-status"]').text()).toBe('执行失败')
      expect(drawer.text()).not.toContain(jobA.job_id)

      // 详情刷新失败清空旧任务，绝不保留上一次成功态
      pipelineApiMock.detail.mockRejectedValueOnce(new Error('503'))
      await drawer.findAll('button').find((b) => b.text().includes('刷新详情'))!.trigger('click')
      await flushPromises()
      expect(drawer.find('[data-testid="sync-detail-execution-status"]').exists()).toBe(false)
      drawer.unmount()

      // 列表刷新失败时先前 succeeded 降级为中性未确认，且补充说明绝不包含“执行成功”
      pipelineApiMock.jobs
        .mockResolvedValueOnce([jobA])
        .mockRejectedValueOnce(new Error('503'))
      const panel = mount(DataPipelineSettingsPanel, { global: { stubs: componentStubs } })
      await flushPromises()
      const refreshBtn = panel.findAll('button').find((b) => b.text().includes('刷新任务记录'))!
      await refreshBtn.trigger('click')
      await flushPromises()
      expect(panel.get('[data-testid="sync-dimension-execution"]').text()).toBe('执行成功')

      await refreshBtn.trigger('click')
      await flushPromises()
      const degraded = panel.get('[data-testid="sync-dimension-execution"]')
      expect(degraded.text()).toBe('状态未确认（上次刷新失败）')
      expect(degraded.classes()).not.toContain('mq-status--success')
      expect(panel.get('[data-testid="pipeline-job-aaaaaaaa-1111-4222-8333-444444444401"]').text()).toContain(
        '上次刷新失败，当前状态待确认',
      )
      expect(panel.get('[data-testid="pipeline-job-aaaaaaaa-1111-4222-8333-444444444401"]').text()).not.toContain(
        '个单元执行成功',
      )
      panel.unmount()
    })

    it('历史任务缺字段兼容且正式数据同步页不含误导文案', async () => {
      const legacyJob: IndependentSyncJob = {
        job_id: 'cccccccc-1111-4222-8333-444444444403',
        status: 'succeeded',
        counts: {},
        cancel_requested: false,
      }
      pipelineApiMock.jobs.mockResolvedValueOnce([legacyJob])
      const panel = mount(DataPipelineSettingsPanel, { global: { stubs: componentStubs } })
      await flushPromises()
      await panel.findAll('button').find((b) => b.text().includes('刷新任务记录'))!.trigger('click')
      await flushPromises()

      const text = panel.text()
      expect(text).toContain(SYNC_STATUS_UNIFIED_NOTE)
      expect(text).toContain('未返回 / 未返回')
      expect(text).toContain('尚未核验')
      expect(text).toContain('本次同步不联动质控')
      expect(text).not.toContain('全部完成')
      expect(text).not.toContain('全部资料齐全')
      expect(text).not.toContain('材料齐全')
      panel.unmount()
    })
  })
})
