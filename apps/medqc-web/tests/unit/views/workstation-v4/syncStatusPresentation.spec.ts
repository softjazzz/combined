import { flushPromises, mount } from '@vue/test-utils'
import { reactive, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { DataPipelineConfiguration, IndependentSyncJob } from '@/api/dataPipelines'
import DataPipelineSettingsPanel from '@/views/workstation-v4/components/system-config/DataPipelineSettingsPanel.vue'
import SyncJobDetailDrawer from '@/views/workstation-v4/components/system-config/SyncJobDetailDrawer.vue'
import QcSyncAndRunControl from '@/views/workstation-v4/components/qc/QcSyncAndRunControl.vue'
import {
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

describe('MEDQC-SYNC-STATUS-UI-FIX-01 永久回归测试（25项场景 + 9项永久不变量）', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    window.sessionStorage.clear()
    pipelineApiMock.configuration.mockResolvedValue(makeConfig())
    pipelineApiMock.jobs.mockResolvedValue([])
    pipelineApiMock.detail.mockResolvedValue(makeJob())
    syncApiMock.getDepartments.mockResolvedValue(['心内科', '骨科'])
    syncApiMock.getStatus.mockResolvedValue({ pg_sync: { is_running: false } })
  })

  describe('同步任务执行状态与数据完整性状态（场景 1~14）', () => {
    it('场景1：40/40接口成功展示执行成功与接口执行进度，数据完整性保持尚未核验且不出现误导文案', () => {
      const view = presentIndependentSyncJob(makeJob())
      expect(view.execution.label).toBe('执行成功')
      expect(view.execution.tone).toBe('success')
      expect(view.execution.progressPercent).toBe(100)
      expect(view.execution.unitSummaryText).toContain('40 / 40')
      expect(view.execution.unitSummaryText).toContain('接口执行进度 100%')
      expect(view.execution.progressText).toContain('不表示数据完整率')
      expect(view.completeness.code).toBe('unverified')
      expect(view.completeness.label).toBe('完整性尚未核验')
      expect(view.completeness.compactLabel).toBe('尚未核验')
      expect(view.completeness.tone).toBe('neutral')
      expect(view.qc.label).toBe('本次同步不联动质控')
      expect(view.execution.label).not.toContain('全部完成')
      expect(view.execution.label).not.toContain('已完成')
      expect(view.completeness.label).not.toContain('全部资料齐全')
    })

    it('场景2：39成功、1来源受限展示执行完成（来源受限）及来源受限完整性提示，不显示全部成功', () => {
      const limitedJob = makeJob({
        job_id: '11111111-2222-4333-8444-555555555502',
        status: 'completed_with_source_limitations',
        counts: {
          units_total: 40,
          units_completed: 39,
          units_limited: 1,
          units_failed: 0,
          fetched: 1150,
          written: 1150,
        },
      })
      const view = presentIndependentSyncJob(limitedJob)
      expect(view.execution.label).toBe('执行完成（来源受限）')
      expect(view.execution.tone).toBe('warning')
      expect(view.execution.unitSummaryText).toContain('39 个接口/单元执行成功')
      expect(view.execution.unitSummaryText).toContain('1 个来源受限')
      expect(view.execution.unitSummaryText).not.toContain('全部成功')
      expect(view.completeness.code).toBe('source_limited_unverified')
      expect(view.completeness.label).toBe('来源受限，完整性尚未核验')
      expect(view.completeness.tone).toBe('warning')
    })

    it('场景3~7：排队中、执行中、执行失败、等待恢复、已取消准确映射', () => {
      expect(resolveSyncExecutionStatus({ status: 'queued' })).toMatchObject({
        label: '排队中',
        tone: 'neutral',
      })
      expect(resolveSyncExecutionStatus({ status: 'running' })).toMatchObject({
        label: '执行中',
        tone: 'info',
      })
      expect(resolveSyncExecutionStatus({ status: 'failed' })).toMatchObject({
        label: '执行失败',
        tone: 'danger',
      })
      expect(resolveSyncExecutionStatus({ status: 'recovery_required' })).toMatchObject({
        label: '等待恢复',
        tone: 'warning',
      })
      expect(resolveSyncExecutionStatus({ status: 'cancelled' })).toMatchObject({
        label: '已取消',
        tone: 'neutral',
      })
    })

    it('场景8：未知任务状态保守显示状态未知，绝不误判为正常或排队中', () => {
      const unknownExec = resolveSyncExecutionStatus({ status: 'mystery_backend_state' })
      expect(unknownExec.label).toBe('状态未知（mystery_backend_state）')
      expect(unknownExec.tone).toBe('neutral')
      expect(unknownExec.isConfirmedSuccess).toBe(false)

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

    it('场景9：抽取及写入数量一致（fetched===written）但完整性仍为尚未核验', () => {
      const view = presentIndependentSyncJob(
        makeJob({
          status: 'succeeded',
          counts: { units_total: 10, units_completed: 10, fetched: 500, written: 500 },
        }),
      )
      expect(view.execution.fetched).toBe(500)
      expect(view.execution.written).toBe(500)
      expect(view.completeness.code).toBe('unverified')
      expect(view.completeness.label).toBe('完整性尚未核验')
      expect(view.completeness.tone).toBe('neutral')
    })

    it('场景10：抽取0条且任务成功时不推导资料完整，也不推导临床事件未发生或数据缺口', () => {
      const view = presentIndependentSyncJob(
        makeJob({
          status: 'succeeded',
          counts: { units_total: 40, units_completed: 40, fetched: 0, written: 0 },
        }),
      )
      expect(view.execution.label).toBe('执行成功')
      expect(view.completeness.code).toBe('unverified')
      expect(view.completeness.label).toBe('完整性尚未核验')
      expect(view.completeness.code).not.toBe('gap_detected')
      expect(view.zeroRowsNote).toBe(ZERO_ROWS_CLINICAL_NOTE)
    })

    it('场景11：存在发布回执但缺少完整性证明时保持尚未核验', () => {
      const completeness = resolveDataCompletenessStatus({
        executionStatus: 'succeeded',
        publishReceiptPresent: true,
        coverageProof: null,
      })
      expect(completeness.code).toBe('unverified')
      expect(completeness.label).toBe('完整性尚未核验')
      expect(completeness.tone).toBe('neutral')
      expect(completeness.detail).toContain('发布回执存在')
    })

    it('场景12：仅当后端给出适用范围的明确缺失证据时展示已发现数据缺口', () => {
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
      expect(gap.tone).toBe('warning')
      expect(gap.detail).toContain('会诊记录缺失')

      // 范围不匹配时不得误判为当前范围缺口
      const outOfScope = resolveDataCompletenessStatus({
        executionStatus: 'succeeded',
        coverageProof: {
          status: 'gap_detected',
          scopeMatches: false,
          gapCount: 2,
          gapReasons: ['其他任务缺口'],
        },
      })
      expect(outOfScope.code).toBe('unverified')
    })

    it('场景13：完整性证明字段不存在时回退尚未核验；仅可靠范围证明才显示完整性已核验', () => {
      const missing = resolveDataCompletenessStatus({ executionStatus: 'succeeded' })
      expect(missing.code).toBe('unverified')
      expect(missing.label).toBe('完整性尚未核验')

      // 缺少 proofId 或 scopeMatches=false 不得伪造完整性已核验
      const incompleteProof = resolveDataCompletenessStatus({
        executionStatus: 'succeeded',
        coverageProof: { status: 'verified', verified: true, scopeMatches: false, proofId: 'p-1' },
      })
      expect(incompleteProof.code).toBe('unverified')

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
      expect(validProof.label).toBe('完整性已核验')
      expect(validProof.tone).toBe('success')
    })

    it('场景14：权限不足或元数据不可用显示核验受限，不自动认定存在实际数据缺失', () => {
      const restricted = resolveDataCompletenessStatus({
        executionStatus: 'succeeded',
        permissionRestricted: true,
      })
      expect(restricted.code).toBe('verification_limited')
      expect(restricted.label).toBe('核验受限')
      expect(restricted.tone).toBe('neutral')
      expect(restricted.detail).toContain('不自动认定存在实际数据缺失')

      const metaMissing = resolveDataCompletenessStatus({
        executionStatus: 'succeeded',
        metadataUnavailable: true,
      })
      expect(metaMissing.code).toBe('verification_limited')
      expect(metaMissing.label).toBe('核验受限')
    })
  })

  describe('病历质控状态独立统计与联动入口（场景 15~21）', () => {
    it('场景15：同步任务未关联质控时不显示质控成功', () => {
      const standalone = resolveQcLinkageStatus({ mode: 'standalone_sync' })
      expect(standalone.label).toBe('本次同步不联动质控')
      expect(standalone.tone).toBe('neutral')

      const unlinked = resolveQcLinkageStatus({ mode: 'linked_qc' })
      expect(unlinked.label).toBe('未关联质控任务')
      expect(unlinked.tone).toBe('neutral')
      expect(unlinked.label).not.toContain('成功')
    })

    it('场景16：同步成功但质控创建失败时，同步与质控两维度独立展示', async () => {
      syncApiMock.triggerSync.mockResolvedValueOnce({
        success: true,
        auto_qc: {
          status: 'enqueue_failed',
          scene: 'running',
          eligible_records: 5,
          queued_records: 0,
          job_id: '',
          reason_code: 'queue_unavailable',
        },
      })
      const wrapper = mount(QcSyncAndRunControl, {
        props: { carePhase: 'inpatient', department: '心内科' },
      })
      await wrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
      await wrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
      await flushPromises()

      expect(wrapper.get('[data-testid="sync-and-qc-dim-sync"]').text()).toBe('执行成功')
      expect(wrapper.get('[data-testid="sync-and-qc-dim-completeness"]').text()).toBe('尚未核验')
      expect(wrapper.get('[data-testid="sync-and-qc-dim-qc"]').text()).toBe('执行失败')
      wrapper.unmount()
    })

    it('场景17：质控正在执行时展示质控中，数据完整性仍为尚未核验', async () => {
      syncApiMock.triggerSync.mockResolvedValueOnce({
        success: true,
        auto_qc: {
          status: 'queued',
          scene: 'running',
          eligible_records: 3,
          queued_records: 3,
          job_id: 'qc-job-running-1',
        },
      })
      batchJobMock.getSichuanWorkspaceBatchJob.mockResolvedValueOnce({
        success: true,
        data: { id: 'qc-job-running-1', status: 'running', total_records: 3 },
      })
      const wrapper = mount(QcSyncAndRunControl, {
        props: { carePhase: 'inpatient', department: '心内科' },
      })
      await wrapper.get('[data-testid="sync-and-qc-trigger"]').trigger('click')
      await wrapper.get('[data-testid="sync-and-qc-confirm"]').trigger('click')
      await flushPromises()

      expect(wrapper.get('[data-testid="sync-and-qc-dim-sync"]').text()).toBe('执行成功')
      expect(wrapper.get('[data-testid="sync-and-qc-dim-completeness"]').text()).toBe('尚未核验')
      expect(wrapper.get('[data-testid="sync-and-qc-dim-qc"]').text()).toBe('质控中')
      wrapper.unmount()
    })

    it('场景18：质控已出结果且存在待核实时明确展示已出结果（存在待核实）及待核实数量', async () => {
      syncApiMock.triggerSync.mockResolvedValueOnce({
        success: true,
        auto_qc: {
          status: 'queued',
          scene: 'final',
          eligible_records: 30,
          queued_records: 30,
          job_id: 'qc-job-gap-1',
        },
      })
      batchJobMock.getSichuanWorkspaceBatchJob.mockResolvedValueOnce({
        success: true,
        data: {
          id: 'qc-job-gap-1',
          status: 'completed',
          total_records: 30,
          rule_count: 52,
          issue_records: 18,
          failed_count: 0,
          summary: {
            non_compliant_count: 18,
            data_gap_count: 14,
            technical_failure_count: 0,
            not_applicable_count: 120,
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
      expect(wrapper.get('[data-testid="sync-and-qc-dim-qc"]').text()).toBe('已出结果（存在待核实）')
      const metricsText = wrapper.get('[data-testid="sync-and-qc-dim-qc-metrics"]').text()
      expect(metricsText).toContain('纳入病历 30 份')
      expect(metricsText).toContain('已发现不合规 18 项')
      expect(metricsText).toContain('待核实 14 项')
      expect(metricsText).toContain('技术失败 0 项')
      expect(metricsText).toContain('不适用 120 项')
      wrapper.unmount()
    })

    it('场景19：质控已出结果且存在技术失败时展示部分执行失败，且技术失败不计入待核实', () => {
      const qc = resolveQcLinkageStatus({
        mode: 'linked_qc',
        linkedJob: {
          jobId: 'qc-tech-1',
          status: 'completed',
          totalRecords: 10,
          executedRules: 52,
          nonCompliantCount: 2,
          dataGapCount: 5,
          technicalFailureCount: 3,
          notApplicableCount: 20,
          failedRecordCount: 1,
        },
      })
      expect(qc.code).toBe('partial_failed')
      expect(qc.label).toBe('部分执行失败')
      expect(qc.tone).toBe('danger')
      expect(qc.metricsText).toContain('待核实 5 项')
      expect(qc.metricsText).toContain('技术失败 3 项')
      expect(qc.metricsText).not.toContain('待核实 8 项')
    })

    it('场景20：质控完成但包含不合规项时不暗示全部合规', () => {
      const qc = resolveQcLinkageStatus({
        mode: 'linked_qc',
        linkedJob: {
          jobId: 'qc-defect-1',
          status: 'completed',
          totalRecords: 12,
          executedRules: 52,
          nonCompliantCount: 4,
          dataGapCount: 0,
          technicalFailureCount: 0,
          notApplicableCount: 10,
        },
      })
      expect(qc.code).toBe('results_ready')
      expect(qc.label).toBe('已出结果')
      expect(qc.tone).toBe('warning')
      expect(qc.metricsText).toContain('已发现不合规 4 项')
      expect(qc.detail).toContain('不等于全部病历合规')
    })

    it('场景21：质控全部执行但包含不适用项时，不适用与待核实严格分别统计', () => {
      const qc = resolveQcLinkageStatus({
        mode: 'linked_qc',
        linkedJob: {
          jobId: 'qc-na-1',
          status: 'completed',
          totalRecords: 10,
          executedRules: 52,
          compliantCount: 35,
          nonCompliantCount: 0,
          dataGapCount: 0,
          technicalFailureCount: 0,
          notApplicableCount: 17,
        },
      })
      expect(qc.label).toBe('已出结果')
      expect(qc.tone).toBe('success')
      expect(qc.metricsText).toContain('待核实 0 项')
      expect(qc.metricsText).toContain('不适用 17 项')
    })
  })

  describe('组件交互、兼容与错误回退（场景 22~25）', () => {
    it('场景22：多任务切换时详情抽屉与列表状态绝不串用', async () => {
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
      pipelineApiMock.detail
        .mockResolvedValueOnce(jobA)
        .mockResolvedValueOnce(jobB)

      const drawer = mount(SyncJobDetailDrawer, {
        props: { jobId: jobA.job_id, canRetry: true },
        global: { stubs: componentStubs },
      })
      await flushPromises()
      expect(drawer.get('[data-testid="sync-detail-execution-status"]').text()).toBe('执行成功')
      expect(drawer.get('[data-testid="sync-detail-completeness-status"]').text()).toBe('完整性尚未核验')

      await drawer.setProps({ jobId: jobB.job_id })
      await flushPromises()
      expect(drawer.get('[data-testid="sync-detail-execution-status"]').text()).toBe('执行失败')
      expect(drawer.text()).not.toContain(jobA.job_id)
      drawer.unmount()
    })

    it('场景23：历史任务缺少新增展示字段时安全兼容不抛错', async () => {
      const legacyJob: IndependentSyncJob = {
        job_id: 'cccccccc-1111-4222-8333-444444444403',
        status: 'succeeded',
        counts: {},
        cancel_requested: false,
      }
      pipelineApiMock.jobs.mockResolvedValueOnce([legacyJob])
      const wrapper = mount(DataPipelineSettingsPanel, {
        global: { stubs: componentStubs },
      })
      await flushPromises()
      await wrapper.findAll('button').find((b) => b.text().includes('刷新任务记录'))!.trigger('click')
      await flushPromises()

      expect(wrapper.get('[data-testid="sync-dimension-execution"]').text()).toBe('执行成功')
      expect(wrapper.get('[data-testid="sync-dimension-completeness"]').text()).toBe('尚未核验')
      expect(wrapper.get('[data-testid="sync-dimension-qc"]').text()).toBe('本次同步不联动质控')
      expect(wrapper.text()).toContain('未返回 / 未返回')
      wrapper.unmount()
    })

    it('场景24：接口请求失败时不保留上一次执行成功作为当前确认状态', async () => {
      // 纯函数级别
      const failedExec = resolveSyncExecutionStatus({ status: 'succeeded', requestFailed: true })
      expect(failedExec.isConfirmedSuccess).toBe(false)
      expect(failedExec.label).toBe('状态读取失败（未确认）')
      expect(failedExec.tone).not.toBe('success')

      // 列表组件级别：先前为 succeeded，刷新失败后降级为中性未确认，不再保留绿色“执行成功”
      pipelineApiMock.jobs
        .mockResolvedValueOnce([makeJob({ status: 'succeeded' })])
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
      panel.unmount()

      // 详情抽屉级别：先前为 succeeded，刷新详情失败后清空旧任务展示，绝不保留上一次成功态
      pipelineApiMock.detail
        .mockResolvedValueOnce(makeJob({ status: 'succeeded' }))
        .mockRejectedValueOnce(new Error('503'))
      const drawer = mount(SyncJobDetailDrawer, {
        props: { jobId: makeJob().job_id, canRetry: false },
        global: { stubs: componentStubs },
      })
      await flushPromises()
      expect(drawer.get('[data-testid="sync-detail-execution-status"]').text()).toBe('执行成功')
      await drawer.findAll('button').find((b) => b.text().includes('刷新详情'))!.trigger('click')
      await flushPromises()
      expect(drawer.find('[data-testid="sync-detail-execution-status"]').exists()).toBe(false)
      expect(drawer.text()).toContain('未保留上一次成功状态')
      drawer.unmount()
    })

    it('场景25：刷新页面/任务列表后状态与后端最新返回完全一致', async () => {
      pipelineApiMock.jobs
        .mockResolvedValueOnce([makeJob({ status: 'queued', counts: { units_total: 40, units_completed: 0 } })])
        .mockResolvedValueOnce([makeJob({ status: 'running', counts: { units_total: 40, units_completed: 18 } })])
        .mockResolvedValueOnce([
          makeJob({
            status: 'completed_with_source_limitations',
            counts: { units_total: 40, units_completed: 39, units_limited: 1, written: 990 },
          }),
        ])
      const panel = mount(DataPipelineSettingsPanel, { global: { stubs: componentStubs } })
      await flushPromises()
      const refreshBtn = panel.findAll('button').find((b) => b.text().includes('刷新任务记录'))!

      await refreshBtn.trigger('click')
      await flushPromises()
      expect(panel.get('[data-testid="sync-dimension-execution"]').text()).toBe('排队中')

      await refreshBtn.trigger('click')
      await flushPromises()
      expect(panel.get('[data-testid="sync-dimension-execution"]').text()).toBe('执行中')

      await refreshBtn.trigger('click')
      await flushPromises()
      expect(panel.get('[data-testid="sync-dimension-execution"]').text()).toBe('执行完成（来源受限）')
      expect(panel.get('[data-testid="sync-dimension-completeness"]').text()).toBe('来源受限，尚未核验')
      panel.unmount()
    })
  })

  describe('九项永久业务边界不变量', () => {
    it('不变量1~4：succeeded、40/40、100%、0行均不能推导材料完整或临床事件未发生', () => {
      const fullJob = makeJob({
        status: 'succeeded',
        counts: { units_total: 40, units_completed: 40, fetched: 0, written: 0 },
      })
      const view = presentIndependentSyncJob(fullJob)
      expect(view.execution.progressPercent).toBe(100)
      expect(view.completeness.code).toBe('unverified')
      expect(view.completeness.tone).toBe('neutral')
      expect(view.zeroRowsNote).toContain('不能推导临床未发生相应诊疗事件')
    })

    it('不变量5~8：已出结果不推导全部合规、待核实不被吞并、技术失败不计入待核实、未关联不显示质控成功', () => {
      const withDefects = resolveQcLinkageStatus({
        mode: 'linked_qc',
        linkedJob: {
          status: 'completed',
          nonCompliantCount: 3,
          dataGapCount: 7,
          technicalFailureCount: 2,
          notApplicableCount: 11,
        },
      })
      expect(withDefects.label).toBe('部分执行失败')
      expect(withDefects.metricsText).toContain('待核实 7 项')
      expect(withDefects.metricsText).toContain('技术失败 2 项')
      expect(withDefects.metricsText).toContain('不适用 11 项')
      expect(withDefects.metricsText).toContain('已发现不合规 3 项')

      const unlinked = resolveQcLinkageStatus({ mode: 'linked_qc' })
      expect(unlinked.tone).toBe('neutral')
      expect(unlinked.label).toBe('未关联质控任务')
    })

    it('不变量9：正式数据同步页面展示不包含“全部完成”“全部资料齐全”等误导结论且包含统一说明', async () => {
      pipelineApiMock.jobs.mockResolvedValueOnce([makeJob({ status: 'succeeded' })])
      const panel = mount(DataPipelineSettingsPanel, { global: { stubs: componentStubs } })
      await flushPromises()
      await panel.findAll('button').find((b) => b.text().includes('刷新任务记录'))!.trigger('click')
      await flushPromises()

      const text = panel.text()
      expect(text).toContain(SYNC_STATUS_UNIFIED_NOTE)
      expect(text).toContain('执行成功')
      expect(text).toContain('尚未核验')
      expect(text).toContain('本次同步不联动质控')
      expect(text).not.toContain('全部完成')
      expect(text).not.toContain('全部资料齐全')
      expect(text).not.toContain('材料齐全')
      panel.unmount()
    })
  })
})
