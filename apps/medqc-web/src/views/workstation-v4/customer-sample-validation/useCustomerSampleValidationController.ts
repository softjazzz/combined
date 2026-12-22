import { SAMPLE_RULE_SET_RUN_TIMEOUT_MS } from '@/config/requestTimeouts'
import { serializeCaseRecordKey } from '../utils/caseRecordKey'
import { useWorkstationConfirmation } from '@/components/layout/workstationConfirmation'
import { computed, h, onBeforeUnmount, onMounted, onUnmounted, ref } from 'vue'
import { deferredComponent } from './deferredComponent'
import { useRoute, useRouter } from 'vue-router'
import { message } from 'ant-design-vue'
import type { UploadFile, UploadProps } from 'ant-design-vue'
import { InboxOutlined } from '@ant-design/icons-vue'
import type { TableColumnsType } from 'ant-design-vue'
import { Compass, FilePlus2, History, Settings2, Trash2 } from 'lucide-vue-next'
import type {
  ManualSamplePool,
  ManualSamplePoolRecord,
  ManualSampleValidationMode,
  ManualSampleValidationRuleSet,
  ManualSamplePoolRunResult,
  ManualLuxian0609RuleCatalogItem,
  ManualSamplePoolSyncJob,
  SyncPhase,
} from './types'
import {
  exportLuxian0609EvaluationReport,
  getLatestManualSamplePoolSyncJob,
  getManualSamplePoolItems,
  getManualSamplePoolSyncJob,
  getManualSamplePoolRecords,
  importManualSamplePoolByUpload,
  listLuxian0609CustomerRules,
  listManualSampleValidationRuleSets,
  listManualSamplePools,
  matchManualSamplePool,
  runManualSamplePool,
  syncManualSamplePoolRecords,
} from '@/services/manual-case-sample-service'
import { llmConfigService } from '@/services/llmConfigService'
import { getActivePinia } from 'pinia'
import { useAuthStore } from '@/stores/auth'
import { isGlobalSystemAdminUser } from '@/utils/globalAdminScope'
import { syntheticCaseRuleFamilies } from './syntheticCaseTemplates'
import { testRecordDocumentTypeOptions } from './syntheticCaseBuilder'
import { downloadBlob, normalizeBatchExportBlob } from './batchExport'
import {
  cancelSichuanWorkspaceBatchJob,
  exportSichuanWorkspaceBatchJob,
  getLatestLuxian0609RecordResult,
  getSichuanWorkspaceBatchJob,
  getSichuanWorkspaceBatchJobDebugSnapshot,
  reviewSichuanWorkspaceBatchJob,
} from '@/services/sichuan-rule-workspace-service'
import type { CopyDiffContext } from './copyQcDiff'
const QCReviewDrawer = deferredComponent(() => import('@/components/qc/QCReviewDrawer.vue'), 'QCReviewDrawer')
const SemanticRulesBatchResultDrawer = deferredComponent(() => import('@/views/workstation-v4/semantic-rules/components/SemanticRulesBatchResultDrawer.vue'), 'SemanticRulesBatchResultDrawer')
import CustomerSampleQcTaskStatusBar from './CustomerSampleQcTaskStatusBar.vue'
import LuxianRuleScopePanel from './LuxianRuleScopePanel.vue'
const QCRecordResultComparisonDrawer = deferredComponent(() => import('./QCRecordResultComparisonDrawer.vue'), 'QCRecordResultComparisonDrawer')
const ReadonlyMedicalDocumentContent = deferredComponent(() => import('./ReadonlyMedicalDocumentContent.vue'), 'ReadonlyMedicalDocumentContent')
import {
  CUSTOMER_TEST_POOL_ID,
  formatRecordDateTime,
  isFocusedRecord,
  resolveRecordCreatedDate,
  resolveRecordDisplayCode,
  resolveRecordIdentifier,
  resolveRecordPatientAvatarSrc,
  resolveRecordPatientName,
  resolveRecordPatientTitle,
  sortManualSampleRecordsForDisplay,
} from './recordPresentation'
import {
  buildCachedDeepCloneCopyMeta,
  extractDeepCloneCopyMeta,
  formatEditableCopyDocumentMeta,
  formatEditableCopyOrderGroupMeta,
  isEditableOrderDocument,
  resolveEditableOrderTypeLabel,
  resolveSourceSampleRowIdForLookup,
  verifyUniqueSourceBaselineItem,
  type ExtractedDeepCloneCopyMeta,
} from './editableCopyPresentation'
import { buildBatchJobPresentation } from './batchJobPresentation'
import {
  decidePollReadFailure,
  pollReadFailureMessage,
  resolveTerminalBatchJobStatus,
} from './batchJobPollReadPolicy'
import { useCustomerSampleEditableCopyController } from './useCustomerSampleEditableCopyController'
import { useCustomerSampleSyncPresentation } from './useCustomerSampleSyncPresentation'
import { useCustomerSampleGuide } from './useCustomerSampleGuide'
import { useCustomerSampleHospitalizationSync } from './useCustomerSampleHospitalizationSync'
import { useCustomerSamplePoolManagement } from './useCustomerSamplePoolManagement'
import { useCustomerSampleExactReview } from './useCustomerSampleExactReview'
import {
  bundleStatusHint,
  bundleStatusLabel,
  coverageLabel,
  coverageStatusText,
  formatDateTime,
  getBatchJobStatusTagClass,
  getBatchJobStatusText,
  matchStatusHint,
  matchStatusLabel,
  resolveRecordHospitalizationBadge,
  ruleSetScopeLabel,
  summarizeRuleScopes,
  syncJobStatusColor,
  syncJobStatusText,
  validationModeLabel,
} from './customerSampleValidationPresentation'
import {
  LUXIAN_0609_RULE_SET_KEY,
  LUXIAN_0916_RULE_SET_KEY,
  FORMAL_FAST_SCREEN_FULL_RULE_SET_KEY,
  SC_SAMPLE_RULE_SET_KEY,
  PROGRAMMATIC_RULE_SET_KEY,
  LEGACY_CUSTOMER_RULE_SET_KEY,
  RUN_DUPLICATE_GUARD_MS,
  LUXIAN_0609_RULE_FAMILY_DEFINITIONS,
  fallbackRuleSets,
  type LuxianRuleOption,
  type LuxianRuleFamilyView,
  type SamplePoolRunPayload,
  type LuxianFamilyRunScope,
  type LuxianAggregateJob,
  type ImportWorkflowState,
} from './customerSampleValidationConfig'
import type {
  SichuanBatchJob,
  SichuanBatchJobDebugSnapshot,
  SichuanBatchJobStatus,
} from '@/views/workstation-v4/semantic-rules/types'
import { isBatchJobPollingActive } from '@/views/workstation-v4/semantic-rules/utils/batchJobStatus'

export function useCustomerSampleValidationController() {
  const workstationConfirmation = useWorkstationConfirmation()
  const {
    customerSampleGuideOpen,
    customerSampleGuideStepIndex,
    customerSampleTourCardStyle,
    customerSampleGuideSteps,
    currentCustomerSampleGuideStep,
    isLastCustomerSampleGuideStep,
    customerSampleGuideTargetClass,
    updateCustomerSampleTourCardPosition,
    openCustomerSampleGuide,
    closeCustomerSampleGuide,
    startSyntheticCaseFromGuide,
    goToCustomerSampleGuideStep,
    goToPreviousCustomerSampleGuideStep,
    goToNextCustomerSampleGuideStep,
    openInitialCustomerSampleGuide,
    stopCustomerSampleGuidePositionTimer,
  } = useCustomerSampleGuide({ openTestRecordDrawer })

  const poolLoading = ref(false)
  const route = useRoute()
  const router = useRouter()
  const itemLoading = ref(false)
  const matchLoading = ref(false)
  const runLoading = ref(false)
  const initialConfigLoading = ref(true)
  const initialConfigFailed = ref(false)
  let pageDisposed = false
  let initialQueryPoolHandled = false
  let recordsRequestSequence = 0
  let syncRequestSequence = 0
  const syncLoading = ref(false)
  const importingPool = ref(false)
  const selectedRowKeys = ref<string[]>([])
  const selectedRecordsById = ref<Map<string, ManualSamplePoolRecord>>(new Map())
  const recordsLoadError = ref('')
  const initialQueryJobHandled = ref(false)
  const initialFocusedRecordSearchHandled = ref(false)
  const importModalOpen = ref(false)
  const importFileList = ref<UploadFile[]>([])
  const pools = ref<ManualSamplePool[]>([])
  const selectedPoolId = ref<string>()
  const selectedPool = ref<ManualSamplePool>()
  const records = ref<ManualSamplePoolRecord[]>([])
  const {
    hospitalizationSyncModalOpen,
    hospitalizationSyncSubmitting,
    hospitalizationSyncPreviewLoading,
    hospitalizationSyncPreviewError,
    hospitalizationSyncPreview,
    hospitalizationSyncForm,
    hospitalizationScopeOptions,
    hospitalizationScopeNeedsDischargeRange,
    hospitalizationSyncDepartmentOptions,
    hospitalizationPreviewMetrics,
    hospitalizationSyncCanSubmit,
    hospitalizationSyncOkText,
    refreshHospitalizationScopePreview,
    openHospitalizationSyncModal,
    handleHospitalizationSync,
  } = useCustomerSampleHospitalizationSync({ selectedPoolId, openSyncJob })

  const ruleSets = ref<ManualSampleValidationRuleSet[]>(fallbackRuleSets)
  const selectedRuleSetKey = ref<string>(LUXIAN_0609_RULE_SET_KEY)
  const ruleSetDirectoryFallbackActive = ref(false)
  const internalDiagnosticKeys = ref<string[]>([])
  const internalDiagnosticExpanded = computed(() => internalDiagnosticKeys.value.includes('sheet2'))
  const selectedLuxianCustomerRuleIds = ref<string[]>([])
  const luxian0609RuleCatalog = ref<ManualLuxian0609RuleCatalogItem[]>([])
  const expandedLuxianRuleFamilyKeys = ref<string[]>([])
  const luxianScopeOpen = ref(false)
  const isLuxianScopeExpanded = computed(
    () =>
      luxianScopeOpen.value ||
      (customerSampleGuideOpen.value &&
        currentCustomerSampleGuideStep.value?.target === 'lx0609-scope'),
  )
  const importWorkflow = ref<ImportWorkflowState | null>(null)

  const detailOpen = ref(false)
  const activeRecord = ref<ManualSamplePoolRecord>()
  const reviewDrawerVisible = ref(false)
  const reviewDrawerRecord = ref<{
    id: string
    record_id: string
    institute_id?: string
    patient_id?: string
    visit_id?: string
    patient_name?: string
    department?: string
    discharge_date?: string
    score?: number
    defect_count?: number
    status?: string
  } | null>(null)
  const batchResultOpen = ref(false)
  const batchJobDetail = ref<SichuanBatchJob | null>(null)
  const batchJobLoading = ref(false)
  const batchJobDebugSnapshot = ref<SichuanBatchJobDebugSnapshot | null>(null)
  const batchJobDebugLoading = ref(false)
  const cancelBatchJobLoading = ref(false)
  const reviewBatchJobLoadingId = ref('')
  const currentQcTask = ref<SichuanBatchJob | null>(null)
  const currentQcTaskLoading = ref(false)
  const luxianAggregateOpen = ref(false)
  const luxianAggregateLoading = ref(false)
  const luxianAggregateJobs = ref<LuxianAggregateJob[]>([])
  const luxianAggregateParentJobId = ref('')
  const luxianAggregateErrorMessage = ref('')
  const luxianAggregateSummary = computed(() => {
    const total = luxianAggregateJobs.value.length
    const completed = luxianAggregateJobs.value.filter((item) => item.status === 'completed').length
    const failed = luxianAggregateJobs.value.filter((item) =>
      ['failed', 'canceled'].includes(item.status),
    ).length
    const running = luxianAggregateJobs.value.filter((item) =>
      isBatchJobRunning(item.detail || item.status),
    ).length
    return {
      total,
      completed,
      failed,
      running,
    }
  })
  const luxianAggregateResultOverview = computed(() => {
    const overview = {
      nonCompliant: 0,
      review: 0,
      dataGap: 0,
      notApplicable: 0,
    }

    luxianAggregateJobs.value.forEach((item) => {
      const counts = luxianAggregateDisplayCounts(item)
      overview.nonCompliant += Number(counts.non_compliant || 0)
      overview.review +=
        Number(counts.ai_suggested_non_compliant || 0) + Number(counts.uncertain || 0)
      overview.dataGap += Number(counts.data_gap || 0)
      overview.notApplicable += Number(counts.not_applicable || 0)
    })

    return overview
  })
  const luxianAggregateHeadline = computed(() => {
    if (luxianAggregateErrorMessage.value) {
      return '总任务进度读取受阻，请查看下方原因或手动刷新。'
    }
    const summary = luxianAggregateSummary.value
    const overview = luxianAggregateResultOverview.value
    if (summary.total === 0 && luxianAggregateParentJobId.value) {
      return '正在读取总任务进度，请稍候。'
    }
    const completedText = `已完成 ${summary.completed} / ${summary.total} 个质控族`
    if (summary.running > 0) return `${completedText}，其余结果正在汇总。`
    if (summary.failed > 0) return `${completedText}，${summary.failed} 个质控族需查看异常。`
    const attentionCount = overview.nonCompliant + overview.review
    if (attentionCount > 0) return `${completedText}，发现 ${attentionCount} 项需要优先关注。`
    if (overview.dataGap > 0) return `${completedText}，其中 ${overview.dataGap} 项待补充资料。`
    return `${completedText}，暂未发现需要优先处理的结果。`
  })
  const luxianAggregateSortedJobs = computed(() =>
    [...luxianAggregateJobs.value].sort((left, right) => {
      const priorityDifference =
        luxianAggregateItemPriority(right) - luxianAggregateItemPriority(left)
      if (priorityDifference !== 0) return priorityDifference
      return left.family.name.localeCompare(right.family.name, 'zh-CN')
    }),
  )
  const recordResultComparisonOpen = ref(false)
  const recordResultComparisonFocus = ref<{
    visitId: string
    instituteId: string
    patientId: string
    recordId: string
    recordRef?: string
    patientName?: string
    patientSex?: string
    patientAge?: number
    admissionTime?: string
    dischargeTime?: string
    label: string
  } | null>(null)
  const activeCopyDiffContext = ref<CopyDiffContext | null>(null)
  const recentDeepCloneMetaByVisitId = new Map<string, ExtractedDeepCloneCopyMeta>()
  let copyDiffBaselineGeneration = 0
  const MAX_SYNC_JOB_POLL_FAILURES = 5
  let batchJobGeneration = 0
  let batchJobPollTimer: ReturnType<typeof setInterval> | null = null
  let batchJobPollTick = 0
  let batchJobPollReadFailures = 0
  let batchJobDebugRequestId = 0
  let currentQcTaskGeneration = 0
  let currentQcTaskPollTimer: ReturnType<typeof setInterval> | null = null
  let currentQcTaskPollReadFailures = 0
  let luxianAggregateGeneration = 0
  let luxianAggregateRefreshInFlightGeneration: number | null = null
  let luxianAggregatePollTimer: ReturnType<typeof setInterval> | null = null
  let luxianAggregatePollReadFailures = 0
  const luxianAggregateChildReadFailures = new Map<string, number>()
  const luxianAggregateChildReadStopped = new Set<string>()
  // 仅缓存聚合子任务经由单任务详情接口拉回的终态完整详情，父任务摘要和普通任务绝不写入此缓存。
  const luxianChildFullDetailCache = new Map<string, SichuanBatchJob>()

  function isCacheableLuxianChildDetail(job?: SichuanBatchJob | null): boolean {
    if (!job || isBatchJobRunning(job)) return false
    const kind = String(job.job_kind || '')
      .trim()
      .toLowerCase()
    if (kind === 'parent') return false
    return kind === 'child' || Boolean(String(job.parent_job_id || '').trim())
  }
  let syncJobGeneration = 0
  let syncJobPollTimer: ReturnType<typeof setInterval> | null = null
  const primaryVisibleRefreshedSyncJobs = new Set<string>()
  const syncJobDetail = ref<ManualSamplePoolSyncJob>()
  const syncDetailDrawerOpen = ref(false)
  const dismissedSyncJobId = ref('')
  const {
    exactReviewAcceptance,
    exactReviewLoading,
    exactReviewError,
    exactReviewStatusCards,
    exactReviewReasonTags,
    exactReviewBacklogBuckets,
    backlogBucketCardClass,
    backlogBucketTagClass,
    ensureExactReviewAcceptanceLoaded,
  } = useCustomerSampleExactReview()

  const pagination = ref({
    page: 1,
    pageSize: 20,
    total: 0,
  })

  const {
    poolManagementOpen,
    poolManagementLoading,
    poolManagementQuery,
    managedPools,
    deletingPoolIds,
    poolManagementPagination,
    loadManagedPools,
    openPoolManagement,
    handlePoolManagementSearch,
    poolJobStatusLabel,
    poolDeletionDisabled,
    confirmDeletePool,
  } = useCustomerSamplePoolManagement({
    selectedPoolId,
    selectedPool,
    records,
    pagination,
    selectedRowKeys,
    clearSelectedRecords,
    loadPools,
    restoreCurrentQcTaskForSelectedPool,
  })

  const filters = ref({
    query: '',
    coverageType: undefined as string | undefined,
    matchStatus: undefined as string | undefined,
    includeInBatch: true,
  })
  const importForm = ref({
    poolName: '',
    description: '',
  })
  const runOptions = ref({
    maxParallelRecords: 16,
  })
  const configuredRecordConcurrency = ref(16)
  const selectedValidationMode = ref<ManualSampleValidationMode>('customer')
  const isFormalFastScreenMode = computed(
    () => selectedValidationMode.value === 'formal_fast_screen_full',
  )
  const isSyncedOnlyValidationMode = computed(
    () => selectedValidationMode.value === 'programmatic' || isFormalFastScreenMode.value,
  )
  const lastRunSubmission = ref<{
    key: string
    startedAt: number
    jobId?: string
    jobIds?: string[]
  }>()

  function formatSamplePoolOptionLabel(pool: ManualSamplePool): string {
    const name = String(pool.name || '未命名样本池').trim() || '未命名样本池'
    const total = Number(pool.total_items || 0)
    const countText = `（${total}）`
    return name.endsWith(countText) ? name : `${name}${countText}`
  }

  const poolOptions = computed(() =>
    pools.value.map((item) => ({
      label: formatSamplePoolOptionLabel(item),
      value: item.id,
    })),
  )

  const coverageOptions = [
    { label: '内涵验证', value: 'llm_intrinsic' },
    { label: '程序规则', value: 'programmatic' },
    { label: '未纳入', value: 'unsupported' },
  ]

  const matchStatusOptions = [
    { label: '已关联病历', value: 'matched' },
    { label: '待人工确认', value: 'ambiguous' },
    { label: '未找到病历', value: 'unmatched' },
  ]
  const parallelOptions = computed(() => {
    const maximum = configuredRecordConcurrency.value
    return [...new Set([1, 2, 4, 8, 16, 32, maximum])]
      .filter((value) => value <= maximum)
      .sort((left, right) => left - right)
      .map((value) => ({ label: String(value), value }))
  })

  async function loadExecutionConcurrencyDefault() {
    const authStore = getActivePinia() ? useAuthStore() : null
    if (
      authStore?.user &&
      !isGlobalSystemAdminUser(authStore.userRoles, authStore.user.institute_id)
    ) {
      return
    }
    try {
      const summary = await llmConfigService.getDefaultSummary({ skipErrorToast: true })
      const configured = Number(summary.execution_concurrency?.max_parallel_records ?? 16)
      const normalized = Math.min(32, Math.max(1, Math.trunc(configured) || 16))
      configuredRecordConcurrency.value = normalized
      runOptions.value.maxParallelRecords = normalized
    } catch (error) {
      console.warn('加载系统病历并发设置失败，使用默认值 16', error)
    }
  }
  const selectedRuleSet = computed(() => {
    return (
      ruleSets.value.find((item) => item.rule_set_key === selectedRuleSetKey.value) ||
      fallbackRuleSets.find((item) => item.rule_set_key === selectedRuleSetKey.value) ||
      fallbackRuleSets[0]
    )
  })
  const selectedRuleSetPayloadKey = computed(() =>
    selectedValidationMode.value === 'sc' ? '' : selectedRuleSet.value?.rule_set_key || '',
  )
  const isLuxian0609Mode = computed(
    () => selectedRuleSet.value?.rule_set_key === LUXIAN_0609_RULE_SET_KEY,
  )
  const isLuxian0916Mode = computed(
    () => selectedRuleSet.value?.rule_set_key === LUXIAN_0916_RULE_SET_KEY,
  )
  const luxianRuleFamilies = computed<LuxianRuleFamilyView[]>(() => {
    if (luxian0609RuleCatalog.value.length) {
      return buildLuxian0609RuleFamilies(luxian0609RuleCatalog.value)
    }
    return syntheticCaseRuleFamilies.map((family) => ({
      key: family.key,
      name: family.name,
      description: family.description,
      rules: family.rules.map((rule) => ({
        ruleId: rule.ruleId,
        name: rule.name,
        description: rule.name,
        requiredDocumentsLabel: rule.requiredDocumentsLabel,
      })),
      ruleIds: family.rules.map((rule) => rule.ruleId),
    }))
  })
  const allLuxianRuleIds = computed(() =>
    normalizeLuxianRuleIds(luxianRuleFamilies.value.flatMap((family) => family.ruleIds)),
  )
  const acceptanceOnlyRuleIds = computed(
    () =>
      new Set(
        luxian0609RuleCatalog.value
          .filter((rule) => rule.release_scope === 'acceptance_only')
          .map((rule) => rule.rule_id),
      ),
  )
  const defaultLuxianRuleIds = computed(() =>
    allLuxianRuleIds.value.filter((id) => !acceptanceOnlyRuleIds.value.has(id)),
  )
  const selectedAcceptanceCount = computed(
    () =>
      selectedLuxianCustomerRuleIds.value.filter((id) => acceptanceOnlyRuleIds.value.has(id))
        .length,
  )
  const isAllLuxianRulesSelected = computed(() => {
    if (!allLuxianRuleIds.value.length) return false
    const selected = new Set(selectedLuxianCustomerRuleIds.value)
    return (
      defaultLuxianRuleIds.value.length > 0 &&
      defaultLuxianRuleIds.value.every((ruleId) => selected.has(ruleId))
    )
  })
  const selectedLuxianFamilyCount = computed(
    () =>
      luxianRuleFamilies.value.filter((family) => luxianRuleFamilySelectedCount(family) > 0).length,
  )
  const luxianDefaultRuleCount = computed(() => {
    if (luxian0609RuleCatalog.value.length > 0) {
      return Math.max(0, defaultLuxianRuleIds.value.length)
    }
    return Math.max(
      0,
      Number(selectedRuleSet.value?.rule_count || 71) - acceptanceOnlyRuleIds.value.size,
    )
  })
  const luxianScopeModeText = computed(() => {
    const acceptanceHint =
      acceptanceOnlyRuleIds.value.size > 0
        ? `（另有 ${acceptanceOnlyRuleIds.value.size} 个待验收）`
        : ''
    if (!selectedLuxianCustomerRuleIds.value.length) {
      return `当前将运行：全部 ${luxianDefaultRuleCount.value} 个0609质控点${acceptanceHint}`
    }
    if (selectedAcceptanceCount.value) {
      return `当前将运行：${selectedLuxianCustomerRuleIds.value.length} 个质控点 · 待验收 ${selectedAcceptanceCount.value} 条`
    }
    if (isAllLuxianRulesSelected.value) {
      return acceptanceHint
        ? `当前将运行：全部 ${selectedLuxianCustomerRuleIds.value.length} 个0609质控点${acceptanceHint}`
        : `当前将运行：全部 ${selectedLuxianCustomerRuleIds.value.length} 个质控点`
    }
    return `当前将运行：${selectedLuxianFamilyCount.value} 个质控族 · ${selectedLuxianCustomerRuleIds.value.length} 个质控点`
  })
  const luxianScopeHelperText = computed(() =>
    selectedLuxianCustomerRuleIds.value.length
      ? '已限定本次质控范围；待验收规则须逐条勾选，全选和质控族选择不包含待验收规则。'
      : `未选择时默认运行全部 ${luxianDefaultRuleCount.value} 个 0609 质控点；待验收规则须逐条勾选，全选和质控族选择不包含待验收规则。`,
  )
  const mainRuleSets = computed(() =>
    ruleSets.value.filter(
      (item) =>
        !item.advanced &&
        (item.display_group || 'main') === 'main' &&
        (item.rule_set_key === LUXIAN_0609_RULE_SET_KEY ||
          item.rule_set_key === LUXIAN_0916_RULE_SET_KEY),
    ),
  )
  const selectedRuleSetRuleCountText = computed(() => {
    const count = Number(selectedRuleSet.value?.rule_count || 0)
    return count > 0 ? `${count} 条` : '动态规则数'
  })
  const selectedRuleSetCoverageChips = computed(() => {
    const summary = selectedRuleSet.value?.coverage_summary || {}
    const entries = Object.entries(summary)
    const gate = selectedRuleSet.value?.release_gate_summary
    const evaluation = selectedRuleSet.value?.evaluation_summary
    const freshness = selectedRuleSet.value?.artifact_freshness
    const extraChips: Array<{ label: string; value: string | number; className: string }> = []
    if (selectedRuleSet.value?.rule_set_key === LUXIAN_0609_RULE_SET_KEY) {
      if (freshness?.status && freshness.status !== 'fresh') {
        extraChips.push({
          label: '验收工件',
          value: '需刷新',
          className: 'border-amber-200 bg-amber-50 text-amber-700',
        })
      }
      if (gate) {
        extraChips.push({
          label: gate.release_ready ? '发布闸门' : '闸门未过',
          value: gate.release_ready
            ? '通过'
            : `${Number(gate.passed_checks || 0)}/${Number(gate.passed_checks || 0) + Number(gate.failed_checks || 0) + Number(gate.unverified_checks || 0)}`,
          className: gate.release_ready
            ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
            : 'border-rose-200 bg-rose-50 text-rose-700',
        })
      }
      if (evaluation) {
        extraChips.push(
          {
            label: '三类样本齐备',
            value: Number(evaluation.rules_with_all_case_types || 0),
            className:
              Number(evaluation.rules_with_all_case_types || 0) > 0
                ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
                : 'border-amber-200 bg-amber-50 text-amber-700',
          },
          {
            label: '命中',
            value: Number(evaluation.hit_count || 0),
            className: 'border-sky-200 bg-sky-50 text-sky-700',
          },
          {
            label: '误报',
            value: Number(evaluation.false_positive_count || 0),
            className:
              Number(evaluation.false_positive_count || 0) > 0
                ? 'border-rose-200 bg-rose-50 text-rose-700'
                : 'border-slate-200 bg-slate-50 text-slate-600',
          },
          {
            label: '漏报',
            value: Number(evaluation.false_negative_count || 0),
            className:
              Number(evaluation.false_negative_count || 0) > 0
                ? 'border-rose-200 bg-rose-50 text-rose-700'
                : 'border-slate-200 bg-slate-50 text-slate-600',
          },
          {
            label: '不可判定',
            value: Number(evaluation.unknown_count || 0),
            className:
              Number(evaluation.unknown_count || 0) > 0
                ? 'border-amber-200 bg-amber-50 text-amber-700'
                : 'border-slate-200 bg-slate-50 text-slate-600',
          },
        )
      }
      const pageClosure = selectedRuleSet.value?.page_closure_summary
      if (pageClosure) {
        const capabilityCount = Number(pageClosure.capability_count || 0)
        const passedCapabilities = Number(pageClosure.passed_capabilities || 0)
        extraChips.push({
          label: pageClosure.page_verified ? '页面闭环' : '页面待闭环',
          value: capabilityCount > 0 ? `${passedCapabilities}/${capabilityCount}` : '-',
          className: pageClosure.page_verified
            ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
            : 'border-amber-200 bg-amber-50 text-amber-700',
        })
      }
    }
    if (!entries.length) {
      return [
        {
          label: '覆盖状态',
          value: coverageStatusText(selectedRuleSet.value),
          className: 'border-sky-200 bg-sky-50 text-sky-700',
        },
        ...extraChips,
      ]
    }
    return [
      ...extraChips,
      ...entries.map(([label, value]) => ({
        label,
        value,
        className:
          label.includes('待补') || label.includes('联查')
            ? 'border-amber-200 bg-amber-50 text-amber-700'
            : label.includes('近似')
              ? 'border-cyan-200 bg-cyan-50 text-cyan-700'
              : 'border-emerald-200 bg-emerald-50 text-emerald-700',
      })),
    ]
  })

  const poolRunnableCount = computed(() => {
    const pool = selectedPool.value
    if (isSyncedOnlyValidationMode.value) {
      return pool?.matched_items ?? 0
    }
    if (typeof pool?.ready_items === 'number') {
      return pool.ready_items
    }
    return records.value.filter((record) => isRunnableRecord(record)).length
  })

  const workflowSteps = computed(() => {
    const pool = selectedPool.value
    const runnableValue = poolRunnableCount.value
    return [
      {
        label: '匹配',
        value: pool?.matched_items ?? 0,
        className: (pool?.matched_items ?? 0) > 0 ? 'is-ready' : '',
      },
      {
        label: isSyncedOnlyValidationMode.value ? '同步' : '就绪',
        value: runnableValue,
        className: runnableValue > 0 ? 'is-ready' : '',
      },
      {
        label: '已选',
        value: selectedRecordStats.value.selectedCount,
        className: selectedRecordStats.value.selectedCount > 0 ? 'is-active' : '',
      },
    ]
  })

  const summaryCards = computed(() => {
    const pool = selectedPool.value
    const runnableValue = poolRunnableCount.value
    let runnableHelp = '文书已就绪，可直接开始当前模式质控'
    if (isLuxian0609Mode.value) {
      runnableHelp = '已关联、已同步且文书已就绪的病历可开始0609质控；可再限定 LX0609 质控点范围'
    } else if (isFormalFastScreenMode.value) {
      runnableHelp = '已匹配且已同步，可开始正式 84 条质控'
    } else if (selectedValidationMode.value === 'programmatic') {
      runnableHelp = '已匹配且已同步，可直接开始程序规则验证'
    }
    const latestStatus = pool?.latest_job_status
    return [
      { label: '样本总数', value: pool?.total_items ?? 0, help: '当前样本池导入的记录数' },
      {
        label: '已匹配病历',
        value: pool?.matched_items ?? 0,
        help: '已映射到系统病历主键的样本数',
      },
      {
        label: '可质控病历',
        value: runnableValue,
        help: runnableHelp,
      },
      {
        label: '最近任务状态',
        value: latestStatus ? getBatchJobStatusText(latestStatus) : '暂无',
        help: '可在“更多”中查看最近任务详情',
      },
    ]
  })

  const {
    syncProgress,
    syncCustomerStepText,
    syncHospitalizationSummary,
    syncRecordProgress,
    syncResolvedStats,
    customerFacingSyncError,
    syncResultNotice,
    showSyncStatusBar,
    syncStatusBar,
    stopSyncStatusAutoHideTimer,
  } = useCustomerSampleSyncPresentation({
    syncJobDetail,
    dismissedSyncJobId,
    selectedPool,
    records,
    isRecordSyncedForValidation,
    isSyncJobRunning,
  })

  const importWorkflowSteps = computed(() => {
    const workflow = importWorkflow.value
    if (!workflow) return []
    const isImported = workflow.importedRows > 0
    const isMatched =
      workflow.status === 'matched' ||
      workflow.status === 'syncing' ||
      workflow.status === 'synced' ||
      workflow.status === 'sync_failed'
    const hasNoMatch = workflow.status === 'no_match'
    return [
      {
        label: '1. 导入样本 ID',
        description: isImported ? `已读取 ${workflow.importedRows} 条 ID。` : '等待上传模板。',
        className: isImported
          ? 'border-sky-200 bg-sky-50 text-sky-800'
          : 'border-slate-200 bg-slate-50 text-slate-500',
      },
      {
        label: '2. 匹配源库病历',
        description: workflow.matching
          ? '正在按就诊ID、住院号、病案号匹配源库。'
          : hasNoMatch
            ? '未匹配到病历，请检查 ID 类型或医院数据源配置。'
            : `匹配 ${workflow.matched} 份，待确认 ${workflow.ambiguous} 份，未找到 ${workflow.unmatched} 份。`,
        className: workflow.matching
          ? 'border-blue-200 bg-blue-50 text-blue-800'
          : hasNoMatch
            ? 'border-amber-200 bg-amber-50 text-amber-800'
            : isMatched
              ? 'border-sky-200 bg-sky-50 text-sky-800'
              : 'border-slate-200 bg-slate-50 text-slate-500',
      },
      {
        label: '3. 同步病历文书',
        description:
          workflow.status === 'syncing'
            ? '同步任务已创建，请在下方查看进度。'
            : workflow.status === 'synced'
              ? workflow.message
              : workflow.status === 'sync_failed'
                ? workflow.message
                : workflow.matched > 0
                  ? '可开始同步匹配到的病历文书。'
                  : '匹配到病历后才能同步文书。',
        className:
          workflow.status === 'syncing'
            ? 'border-blue-200 bg-blue-50 text-blue-800'
            : workflow.status === 'sync_failed'
              ? 'border-rose-200 bg-rose-50 text-rose-700'
              : workflow.status === 'synced' || workflow.matched > 0
                ? 'border-sky-200 bg-sky-50 text-sky-800'
                : 'border-slate-200 bg-slate-50 text-slate-500',
      },
    ]
  })

  const currentScopeDescription = computed(() => {
    const total = pagination.value.total || 0
    const matched = records.value.filter((record) => record.match_status === 'matched').length
    const ready = records.value.filter((record) => record.bundle_status === 'ready').length
    const synced = records.value.filter((record) => isRecordSyncedForValidation(record)).length
    const filterLabels = [
      `验证规则集：${selectedRuleSet.value?.rule_set_name || validationModeLabel(selectedValidationMode.value)}`,
      filters.value.coverageType ? `样本范围：${coverageLabel(filters.value.coverageType)}` : '',
      filters.value.matchStatus ? `病历关联：${matchStatusLabel(filters.value.matchStatus)}` : '',
      !isSyncedOnlyValidationMode.value && filters.value.includeInBatch ? '仅看首批样本' : '',
    ].filter(Boolean)
    const countScope = records.value.length < total ? `本页 ${records.value.length} 份中` : '其中'
    const base = isLuxian0609Mode.value
      ? `当前列表展示的是去重后的真实病历池，共 ${total} 份病历；${countScope}已关联 ${matched} 份，可按全量或选定 LX0609 质控点发起验证。`
      : isSyncedOnlyValidationMode.value
        ? `当前列表展示的是去重后的真实病历池，共 ${total} 份病历；${countScope}已关联 ${matched} 份、已同步 ${synced} 份。`
        : `当前列表展示的是去重后的真实病历池，共 ${total} 份病历；${countScope}已关联 ${matched} 份，文书已就绪 ${ready} 份。`
    if (!filterLabels.length) {
      return `${base} ${runnableRequirementHint()}`
    }
    return `${base} 当前筛选：${filterLabels.join('，')}。${runnableRequirementHint()}`
  })

  const selectedRecordStats = computed(() => {
    const currentRecordsById = new Map(records.value.map((record) => [record.id, record]))
    const selectedRecords = selectedRowKeys.value
      .map((key) => currentRecordsById.get(key) || selectedRecordsById.value.get(key))
      .filter((record): record is ManualSamplePoolRecord => Boolean(record))
    const runnableRecords = selectedRecords.filter((record) => isRunnableRecord(record))
    const blockerCounts = selectedRecords.reduce(
      (counts, record) => {
        if (record.match_status === 'ambiguous') {
          counts.ambiguous += 1
        } else if (record.match_status !== 'matched' || !record.matched_visit_id) {
          counts.unmatched += 1
        } else if (!recordRefFromRecord(record) || !sampleItemIdsFromRecord(record).length) {
          counts.identityIncomplete += 1
        } else if (!isRecordSyncedForValidation(record)) {
          counts.notSynced += 1
        } else if (
          (isLuxian0609Mode.value ||
            selectedValidationMode.value === 'customer' ||
            selectedValidationMode.value === 'sc') &&
          record.bundle_status !== 'ready'
        ) {
          counts.bundleNotReady += 1
        }
        return counts
      },
      {
        ambiguous: 0,
        unmatched: 0,
        notSynced: 0,
        bundleNotReady: 0,
        identityIncomplete: 0,
        identityConflict: 0,
      },
    )
    const runnableRecordRefs = runnableRecords
      .map((record) => recordRefFromRecord(record))
      .filter((item): item is NonNullable<SamplePoolRunPayload['record_refs']>[number] =>
        Boolean(item),
      )
    const runnableRecordRefKeys = runnableRecordRefs.map((item) => recordRefKey(item))
    const runnableSampleItemIds = runnableRecords.flatMap((record) =>
      sampleItemIdsFromRecord(record),
    )
    blockerCounts.identityConflict =
      runnableRecordRefKeys.length -
      new Set(runnableRecordRefKeys).size +
      runnableSampleItemIds.length -
      new Set(runnableSampleItemIds).size
    return {
      selectedCount: selectedRecords.length,
      runnableCount: runnableRecords.length,
      blockedCount:
        Math.max(0, selectedRecords.length - runnableRecords.length) +
        (blockerCounts.identityConflict > 0 ? 1 : 0),
      blockerCounts,
      runnableRecordRefs,
      runnableRecordRefKeys,
      runnableSampleItemIds: [...new Set(runnableSampleItemIds)],
    }
  })

  const requiresSelectedRecords = computed(
    () => isFormalFastScreenMode.value || isLuxian0609Mode.value || isLuxian0916Mode.value,
  )

  const runButtonDisabled = computed(
    () =>
      initialConfigLoading.value ||
      initialConfigFailed.value ||
      runLoading.value ||
      !selectedPoolId.value ||
      !selectedPool.value?.total_items ||
      (requiresSelectedRecords.value && selectedRecordStats.value.selectedCount === 0),
  )

  const runButtonActionText = computed(() =>
    isFormalFastScreenMode.value
      ? '开始SC质控'
      : isLuxian0609Mode.value
        ? '开始0609质控'
        : isLuxian0916Mode.value
          ? '开始0916质控'
          : '开始样本验证',
  )

  const runButtonText = computed(() =>
    initialConfigLoading.value
      ? '正在加载配置…'
      : initialConfigFailed.value
        ? '配置加载失败，请刷新'
        : runLoading.value
          ? '正在创建…'
          : requiresSelectedRecords.value
            ? selectedRecordStats.value.selectedCount > 0
              ? `${runButtonActionText.value}（已选 ${selectedRecordStats.value.selectedCount} 份）`
              : '请先选择病历'
            : selectedRecordStats.value.selectedCount > 0
              ? `${runButtonActionText.value}（已选 ${selectedRecordStats.value.selectedCount} 份）`
              : runButtonActionText.value,
  )

  const selectedRunScopeSummary = computed(() => {
    if (isLuxian0916Mode.value) return 'Luxian0916 独立规则包'
    if (!isLuxian0609Mode.value) return validationModeLabel(selectedValidationMode.value)
    if (!selectedLuxianCustomerRuleIds.value.length) return '全量0609'
    const selected = new Set(selectedLuxianCustomerRuleIds.value)
    const fullFamilies = luxianRuleFamilies.value
      .map((family) => ({
        family,
        defaultRuleIds: family.ruleIds.filter(
          (ruleId) => !acceptanceOnlyRuleIds.value.has(ruleId),
        ),
      }))
      .filter(
        ({ defaultRuleIds }) =>
          defaultRuleIds.length > 0 && defaultRuleIds.every((ruleId) => selected.has(ruleId)),
      )
    if (fullFamilies.length > 0) {
      const allSelectedRuleIds = new Set(
        fullFamilies.flatMap(({ defaultRuleIds }) => defaultRuleIds),
      )
      const hasOnlyFullFamilies = selectedLuxianCustomerRuleIds.value.every((ruleId) =>
        allSelectedRuleIds.has(ruleId),
      )
      if (hasOnlyFullFamilies) return `已选${fullFamilies.length}个规则族`
    }
    return `已选${selectedLuxianCustomerRuleIds.value.length}个质控点`
  })

  const paginationConfig = computed(() => ({
    current: pagination.value.page,
    pageSize: pagination.value.pageSize,
    total: pagination.value.total,
    showSizeChanger: true,
    showTotal: (total: number) => `共 ${total} 条`,
    onChange: (page: number, pageSize: number) => {
      pagination.value.page = page
      pagination.value.pageSize = pageSize
      loadRecords()
    },
  }))

  const tableEmptyText = computed(() => `${emptyTitle.value}。${emptyDescription.value}`)

  const emptyTitle = computed(() => {
    if (!selectedPoolId.value) return '请先选择样本池'
    if (!selectedPool.value?.matched_items) return '当前还没有匹配成功的病历'
    if (!pagination.value.total) return '当前筛选条件下没有样本'
    return '暂无样本数据'
  })

  const emptyDescription = computed(() => {
    if (!selectedPoolId.value) {
      return '先选择一个客户样本池，再查看问题样本和匹配状态。'
    }
    if (!selectedPool.value?.matched_items) {
      return '请先执行病历匹配，并确认当前环境已经同步到客户真实病历数据。'
    }
    if (!pagination.value.total) {
      return '可以放宽覆盖类型、匹配状态或关闭“仅首批”后重新查询。'
    }
    return '当前没有可展示的样本。'
  })

  const itemColumns: TableColumnsType<ManualSamplePoolRecord> = [
    {
      title: '编号',
      key: 'record_code',
      width: 150,
      customRender: ({ record }) =>
        h(
          'span',
          {
            class: 'customer-sample-record-code',
            title: resolveRecordIdentifier(record),
          },
          resolveRecordDisplayCode(record),
        ),
    },
    {
      title: '病历',
      key: 'patient',
      width: 300,
      customRender: ({ record }) => {
        const hospitalizationBadge = resolveRecordHospitalizationBadge(record)
        const hospitalizationBadgeStyle = {
          display: 'inline-flex',
          minHeight: '22px',
          flex: '0 0 auto',
          alignItems: 'center',
          border: '1px solid transparent',
          borderRadius: '999px',
          padding: '1px 8px',
          fontSize: '11px',
          fontWeight: '650',
          lineHeight: '18px',
          whiteSpace: 'nowrap',
          ...(hospitalizationBadge.status === 'active'
            ? {
                borderColor: 'rgba(43, 108, 246, 0.14)',
                background: 'rgba(43, 108, 246, 0.075)',
                color: '#0057b8',
              }
            : hospitalizationBadge.status === 'discharged'
              ? {
                  borderColor: 'rgba(71, 85, 105, 0.14)',
                  background: 'rgba(71, 85, 105, 0.07)',
                  color: '#475569',
                }
              : {
                  borderColor: 'rgba(217, 119, 6, 0.14)',
                  background: 'rgba(245, 158, 11, 0.08)',
                  color: '#a16207',
                }),
        }
        return h(
          'div',
          {
            class: 'customer-sample-patient-cell',
            style: {
              display: 'flex',
              alignItems: 'center',
              gap: '10px',
              minWidth: '0',
            },
          },
          [
            h('img', {
              class: 'customer-sample-patient-avatar',
              src: resolveRecordPatientAvatarSrc(record),
              alt: `${resolveRecordPatientName(record) === '-' ? '患者' : resolveRecordPatientName(record)}头像`,
              style: {
                width: '24px',
                height: '24px',
                flex: '0 0 24px',
                borderRadius: '999px',
                objectFit: 'cover',
              },
            }),
            h(
              'div',
              {
                class: 'customer-sample-patient-summary',
                title: resolveRecordPatientTitle(record),
                style: {
                  display: 'flex',
                  minWidth: '0',
                  alignItems: 'center',
                  gap: '8px',
                },
              },
              [
                h(
                  'span',
                  {
                    class: 'customer-sample-patient-name',
                    style: {
                      overflow: 'hidden',
                      maxWidth: '174px',
                      color: 'var(--customer-sample-text)',
                      fontSize: '14px',
                      fontWeight: '700',
                      lineHeight: '20px',
                      textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap',
                    },
                  },
                  resolveRecordPatientTitle(record),
                ),
                h(
                  'span',
                  {
                    class: [
                      'customer-sample-hospitalization-badge',
                      `is-${hospitalizationBadge.status}`,
                    ],
                    title: hospitalizationBadge.title,
                    style: hospitalizationBadgeStyle,
                  },
                  hospitalizationBadge.label,
                ),
              ],
            ),
          ],
        )
      },
    },
    {
      title: '创建日期',
      key: 'created_time',
      width: 120,
      customRender: ({ record }) =>
        h(
          'span',
          { class: 'customer-sample-created-time' },
          resolveRecordCreatedDate(record) || '-',
        ),
    },
    {
      title: '科室',
      dataIndex: 'department',
      width: 120,
      customRender: ({ value }) =>
        h('span', { class: 'customer-sample-department' }, String(value || '-')),
    },
    {
      title: '操作',
      key: 'actions',
      width: 310,
      customRender: ({ record }) =>
        h('div', { class: 'customer-sample-action-cell' }, buildRecordActions(record)),
    },
  ]

  const rowSelection = computed(() => ({
    selectedRowKeys: selectedRowKeys.value,
    preserveSelectedRowKeys: true,
    onChange: (keys: Array<string | number>, selectedRows?: ManualSamplePoolRecord[]) => {
      const normalizedKeys = keys.map((key) => String(key))
      selectedRowKeys.value = normalizedKeys
      const currentRecordsById = new Map(records.value.map((record) => [record.id, record]))
      const selectedRowsById = new Map(
        (selectedRows || [])
          .filter((row): row is ManualSamplePoolRecord => Boolean(row && row.id))
          .map((row) => [row.id, row]),
      )
      const nextMap = new Map<string, ManualSamplePoolRecord>()
      for (const key of normalizedKeys) {
        const resolved =
          currentRecordsById.get(key) ||
          selectedRowsById.get(key) ||
          selectedRecordsById.value.get(key)
        if (resolved) {
          nextMap.set(key, resolved)
        }
      }
      selectedRecordsById.value = nextMap
    },
  }))

  const {
    editableCopyOpen,
    editableCopyLoading,
    editableCopySaving,
    editableCopySaveAndRunLoading,
    editableCopyReadonly,
    editableCopySourceRecord,
    editableCopyDraft,
    editableCopyIsDeepCloneMode,
    editableCopyDiffSummary,
    editableCopySavingMessage,
    isEditableCopyDocumentModified,
    editableCopyNewDocumentType,
    editableCopyDocumentQuery,
    editableCopyDocumentFilter,
    editableCopyOrderTypeFilter,
    editableCopyOrderFilters,
    editableCopyOrderRows,
    editableCopyScopedOrderRows,
    editableCopyEnabledDocumentCount,
    editableCopyVisibleOrderRows,
    editableCopyFilteredDocuments,
    editableCopyDocumentGroups,
    editableCopyActiveDocument,
    openMedicalRecordViewer,
    selectEditableCopyDocument,
    selectEditableCopyOrderGroup,
    isEditableCopyDocumentGroupExpanded,
    toggleEditableCopyDocumentGroup,
    addEditableCopyDocument,
    addEditableCopyOrderDocument,
    removeEditableCopyDocument,
    openEditableCopyDrawer,
    closeEditableCopyDrawer,
    saveEditableCopy,
  } = useCustomerSampleEditableCopyController({
    selectedPool,
    selectedPoolId,
    pools,
    selectedValidationMode,
    selectedRuleSetPayloadKey,
    isLuxian0609Mode,
    selectedLuxianCustomerRuleIds,
    normalizeLuxianRuleIds,
    loadPools,
    loadRecords,
    openBatchJob,
    onDeepCloneCopyCreated(meta) {
      recentDeepCloneMetaByVisitId.set(
        meta.visitId,
        buildCachedDeepCloneCopyMeta({
          tablesCopiedCount: meta.tablesCopiedCount,
          rowsCopiedCount: meta.rowsCopiedCount,
          diffReceipt: meta.diffReceipt,
          sourcePoolId: meta.sourcePoolId,
          sourcePoolName: meta.sourcePoolName,
          sourceRecord: meta.sourceRecord,
        }),
      )
    },
  })

  function ruleSetCardClass(ruleSet: ManualSampleValidationRuleSet): string {
    return ruleSet.rule_set_key === selectedRuleSetKey.value ? 'is-selected' : ''
  }

  function summarizeRecordScope(record: ManualSamplePoolRecord): string {
    const labels = (record.document_scope_labels || []).filter(Boolean)
    if (labels.length) {
      return labels.join(' / ')
    }
    if (selectedValidationMode.value === 'formal_fast_screen_full') {
      return '正式终末全量内涵 84 条'
    }
    if (selectedValidationMode.value === 'programmatic') {
      return '样本硬门槛程序规则包 v1'
    }
    if (selectedValidationMode.value === 'customer') {
      return selectedRuleSet.value?.rule_set_name || '客户专项规则包'
    }
    return summarizeRuleScopes(record.candidate_rule_ids || [])
  }

  function recordScopeHint(record: ManualSamplePoolRecord): string {
    if (selectedValidationMode.value === 'formal_fast_screen_full') {
      return '当前按正式终末全量内涵 84 条执行，不依赖单条样本候选规则。'
    }
    if ((record.document_scope_labels || []).length > 0) {
      return '已按当前病历实际同步到的文书类型识别验证范围。'
    }
    if (selectedValidationMode.value === 'programmatic') {
      return '当前按固定硬门槛程序规则包执行，不再依赖单条样本候选规则。'
    }
    if (selectedValidationMode.value === 'customer') {
      return '当前按选中的客户验证规则集执行，原始 Excel 问题仅作为对照上下文保留。'
    }
    if ((record.candidate_rule_ids || []).length > 0) {
      return '当前仍按样本问题推断范围，待同步后会自动刷新。'
    }
    return '当前还没有可识别的文书范围。'
  }

  function openPatientDoctorWorkstation(record: ManualSamplePoolRecord) {
    if (!record.matched_visit_id || !record.matched_patient_id || !record.matched_institute_id) return
    void router.push({
      name: 'WorkstationV5PatientWorkstation',
      query: {
        institute_id: record.matched_institute_id,
        patient_id: record.matched_patient_id,
        visit_id: record.matched_visit_id,
        name: record.patient_name || '',
        department: record.department || '',
        admission: record.admission_time || '',
        discharge: record.discharge_time || '',
        tab: 'discharge',
        from: '/workstation-v5/customer-sample-validation',
      },
    })
  }

  function buildRecordActions(record: ManualSamplePoolRecord) {
    const actions = []
    if (record.matched_visit_id && record.matched_patient_id && record.matched_institute_id) {
      actions.push(
        h(
          'button',
          {
            type: 'button',
            class: 'customer-sample-secondary-link is-primary',
            'data-testid': 'open-fullscreen-workstation-btn',
            onClick: () => openPatientDoctorWorkstation(record),
          },
          '医生工作台',
        ),
      )
    }
    if (record.matched_visit_id) {
      actions.push(
        h(
          'button',
          {
            type: 'button',
            class: 'customer-sample-secondary-link',
            onClick: () => openMedicalRecordViewer(record),
          },
          '查看病历',
        ),
      )
    }
    if (record.matched_visit_id) {
      actions.push(
        h(
          'button',
          {
            type: 'button',
            class: 'customer-sample-secondary-link is-primary',
            onClick: () => openRecordLatestBatchJob(record),
          },
          '查看结果',
        ),
      )
    }
    if (record.matched_visit_id && record.bundle_status === 'ready') {
      actions.push(
        h(
          'button',
          {
            type: 'button',
            class: 'customer-sample-secondary-link',
            onClick: () => openEditableCopyDrawer(record),
          },
          '创建副本',
        ),
      )
    }
    return actions
  }

  function isRecordSyncedForValidation(record: ManualSamplePoolRecord): boolean {
    return record.sync_status === 'synced' || record.sync_status === 'synthetic_seeded'
  }

  function recordRefFromRecord(
    record: ManualSamplePoolRecord,
  ): NonNullable<SamplePoolRunPayload['record_refs']>[number] | null {
    const instituteId = String(record.matched_institute_id || '').trim()
    const patientId = String(record.matched_patient_id || '').trim()
    const visitId = String(record.matched_visit_id || '').trim()
    if (!instituteId || !patientId || !visitId) return null
    return {
      institute_id: instituteId,
      patient_id: patientId,
      visit_id: visitId,
    }
  }

  function recordRefKey(recordRef: NonNullable<SamplePoolRunPayload['record_refs']>[number]) {
    return serializeCaseRecordKey(recordRef.institute_id, recordRef.patient_id, recordRef.visit_id)
  }

  function sampleItemIdsFromRecord(record: ManualSamplePoolRecord): string[] {
    return (record.sample_item_ids || []).map((item) => String(item || '').trim()).filter(Boolean)
  }

  function isRunnableRecord(record: ManualSamplePoolRecord): boolean {
    const hasExecutionIdentity =
      Boolean(recordRefFromRecord(record)) && sampleItemIdsFromRecord(record).length > 0
    if (isLuxian0609Mode.value) {
      return (
        record.match_status === 'matched' &&
        isRecordSyncedForValidation(record) &&
        record.bundle_status === 'ready' &&
        hasExecutionIdentity
      )
    }
    if (isSyncedOnlyValidationMode.value) {
      return (
        record.match_status === 'matched' &&
        isRecordSyncedForValidation(record) &&
        hasExecutionIdentity
      )
    }
    return (
      record.match_status === 'matched' &&
      isRecordSyncedForValidation(record) &&
      record.bundle_status === 'ready' &&
      hasExecutionIdentity
    )
  }

  function runnableRequirementHint(): string {
    if (isLuxian0609Mode.value) {
      return '泸县0609需使用已关联、已同步且文书就绪的病历发起验证；选择质控族/质控点只限定规则范围，不会限制样本池或病历选择。'
    }
    if (selectedValidationMode.value === 'formal_fast_screen_full') {
      return '未关联真实病历或尚未同步到本地 PG 的病历不会进入正式质控；若后台 final scope 收集不到，会返回终末病历未同步错误。'
    }
    if (selectedValidationMode.value === 'programmatic') {
      return '未关联到真实病历或尚未同步的病历不会进入程序规则批量验证。'
    }
    return '未关联到真实病历或文书未就绪的病历不会进入当前规则集验证。'
  }

  function selectedRecordNotRunnableMessage(): string {
    if (isLuxian0609Mode.value) {
      return '当前选中的病历还未完成病历关联、同步或文书准备，暂时无法开始0609质控'
    }
    if (selectedValidationMode.value === 'formal_fast_screen_full') {
      return '当前选中的病历还未完成匹配或同步，暂时无法发起正式质控 84 条'
    }
    if (selectedValidationMode.value === 'programmatic') {
      return '当前选中的病历还未完成匹配或同步，暂时无法发起程序规则验证'
    }
    return '当前选中的病历还未完成匹配、同步或 bundle 准备，暂时无法发起验证'
  }

  function selectedRecordBlockerMessage(): string {
    const { selectedCount, blockerCounts } = selectedRecordStats.value
    const reasons = [
      blockerCounts.ambiguous > 0 ? `匹配有歧义 ${blockerCounts.ambiguous} 份` : '',
      blockerCounts.unmatched > 0 ? `未关联病历 ${blockerCounts.unmatched} 份` : '',
      blockerCounts.notSynced > 0 ? `尚未同步 ${blockerCounts.notSynced} 份` : '',
      blockerCounts.bundleNotReady > 0 ? `病历包未就绪 ${blockerCounts.bundleNotReady} 份` : '',
      blockerCounts.identityIncomplete > 0
        ? `病例三坐标或样本标识不完整 ${blockerCounts.identityIncomplete} 份`
        : '',
      blockerCounts.identityConflict > 0 ? '病例三坐标或样本标识存在冲突' : '',
    ].filter(Boolean)
    return `已选 ${selectedCount} 份病历，完整范围未提交：${reasons.join('，')}。请处理后重试`
  }

  function clearSelectedRecords() {
    selectedRowKeys.value = []
    selectedRecordsById.value = new Map()
  }

  function handleLuxianScopeToggle(event: Event) {
    const target = event.target as HTMLDetailsElement | null
    if (!target) return
    luxianScopeOpen.value = Boolean(target.open)
  }

  function scrollToLuxianScope() {
    luxianScopeOpen.value = true
    const target = document.getElementById('customer-sample-luxian-scope')
    if (!target) return
    ;(target as HTMLDetailsElement).open = true
    target.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
  }

  function normalizeRuleSetKey(
    ruleSetKey: unknown,
    validationMode: ManualSampleValidationMode,
  ): string {
    const normalizedKey = String(ruleSetKey || '').trim()
    if (normalizedKey) return normalizedKey
    if (validationMode === 'sc') return SC_SAMPLE_RULE_SET_KEY
    return normalizedKey
  }

  function normalizeRuleSetItem(raw: ManualSampleValidationRuleSet): ManualSampleValidationRuleSet {
    const validationMode = normalizeValidationMode(raw.validation_mode || 'customer')
    const ruleIds = Array.isArray(raw.rule_ids)
      ? raw.rule_ids.map((item) => String(item))
      : undefined
    const ruleCount = Number(raw.rule_count ?? ruleIds?.length ?? 0)
    const ruleSetKey = normalizeRuleSetKey(raw.rule_set_key, validationMode)
    return {
      ...raw,
      rule_set_key: ruleSetKey,
      rule_set_name: String(raw.rule_set_name || ruleSetKey || validationModeLabel(validationMode)),
      rule_set_version: String(raw.rule_set_version || 'v1'),
      scope: String(
        raw.scope || (validationMode === 'formal_fast_screen_full' ? 'final' : 'running'),
      ),
      rule_ids: ruleIds,
      rule_count: Number.isFinite(ruleCount) ? ruleCount : 0,
      validation_mode: validationMode,
      advanced: Boolean(raw.advanced),
      display_group: raw.display_group || (raw.advanced ? 'advanced' : 'main'),
    }
  }

  function buildRuleSetDirectory(
    items: ManualSampleValidationRuleSet[],
  ): ManualSampleValidationRuleSet[] {
    const fallbackByKey = new Map(fallbackRuleSets.map((item) => [item.rule_set_key, item]))
    const mergedByKey = new Map<string, ManualSampleValidationRuleSet>()
    for (const item of fallbackRuleSets) {
      mergedByKey.set(item.rule_set_key, item)
    }
    for (const raw of items) {
      const normalized = normalizeRuleSetItem(raw)
      if (!normalized.rule_set_key) continue
      const fallback = fallbackByKey.get(normalized.rule_set_key)
      mergedByKey.set(normalized.rule_set_key, {
        ...(fallback || {}),
        ...normalized,
        advanced: normalized.advanced ?? fallback?.advanced ?? false,
        display_group: normalized.display_group || fallback?.display_group || 'main',
      })
    }
    const priority = [
      LUXIAN_0609_RULE_SET_KEY,
      LUXIAN_0916_RULE_SET_KEY,
      FORMAL_FAST_SCREEN_FULL_RULE_SET_KEY,
      SC_SAMPLE_RULE_SET_KEY,
      PROGRAMMATIC_RULE_SET_KEY,
      LEGACY_CUSTOMER_RULE_SET_KEY,
    ]
    return Array.from(mergedByKey.values()).sort((left, right) => {
      const leftIndex = priority.indexOf(left.rule_set_key)
      const rightIndex = priority.indexOf(right.rule_set_key)
      const leftRank = leftIndex >= 0 ? leftIndex : priority.length
      const rightRank = rightIndex >= 0 ? rightIndex : priority.length
      if (leftRank !== rightRank) return leftRank - rightRank
      if (Boolean(left.advanced) !== Boolean(right.advanced)) return left.advanced ? 1 : -1
      return left.rule_set_name.localeCompare(right.rule_set_name, 'zh-CN')
    })
  }

  function normalizeLuxianCatalogRule(
    rule: ManualLuxian0609RuleCatalogItem,
  ): LuxianRuleOption | null {
    const ruleId = normalizeLuxianRuleIds([rule.rule_id || rule.rule_code || ''])[0]
    if (!ruleId) return null
    const requiredDocumentsLabel =
      rule.required_documents_label ||
      (Array.isArray(rule.applicable_document_labels)
        ? rule.applicable_document_labels.join('、')
        : '')
    return {
      ruleId,
      releaseScope: rule.release_scope,
      name: String(rule.name || rule.description || ruleId).trim() || ruleId,
      description: String(rule.description || rule.name || '').trim(),
      requiredDocumentsLabel: String(requiredDocumentsLabel || '').trim(),
    }
  }

  function buildLuxian0609RuleFamilies(
    rules: ManualLuxian0609RuleCatalogItem[],
  ): LuxianRuleFamilyView[] {
    const ruleById = new Map<string, LuxianRuleOption>()
    rules.forEach((rule) => {
      const normalized = normalizeLuxianCatalogRule(rule)
      if (normalized) {
        ruleById.set(normalized.ruleId, normalized)
      }
    })
    const usedRuleIds = new Set<string>()
    const families: LuxianRuleFamilyView[] = LUXIAN_0609_RULE_FAMILY_DEFINITIONS.map((family) => {
      const familyRules = family.ruleIds
        .map((ruleId) => ruleById.get(ruleId))
        .filter((rule): rule is LuxianRuleOption => Boolean(rule))
      familyRules.forEach((rule) => usedRuleIds.add(rule.ruleId))
      return {
        key: family.key,
        name: family.name,
        description: family.description,
        rules: familyRules,
        ruleIds: familyRules.map((rule) => rule.ruleId),
      }
    }).filter((family) => family.rules.length > 0)

    const uncategorizedRules = Array.from(ruleById.values())
      .filter((rule) => !usedRuleIds.has(rule.ruleId))
      .sort((left, right) => left.ruleId.localeCompare(right.ruleId))
    if (uncategorizedRules.length) {
      families.push({
        key: 'other',
        name: '其他',
        description: '后端目录中未归入固定业务族的 LX0609 质控点。',
        rules: uncategorizedRules,
        ruleIds: uncategorizedRules.map((rule) => rule.ruleId),
      })
    }
    return families
  }

  function openTestRecordDrawer() {
    const selectedRuleIds = isLuxian0609Mode.value
      ? normalizeLuxianRuleIds(selectedLuxianCustomerRuleIds.value)
      : []
    const routeTarget: { name: string; query?: Record<string, string> } = {
      name: 'WorkstationV4SyntheticCaseNew',
    }
    if (selectedRuleIds.length) {
      routeTarget.query = {
        ruleIds: selectedRuleIds.join(','),
        ruleFamily: resolveLuxianRuleFamilyKey(selectedRuleIds),
      }
    }
    router.push(routeTarget)
  }

  function toggleInternalDiagnostic() {
    const shouldOpen = !internalDiagnosticKeys.value.includes('sheet2')
    internalDiagnosticKeys.value = shouldOpen ? ['sheet2'] : []
    if (shouldOpen) {
      void ensureExactReviewAcceptanceLoaded()
    }
  }

  function isSheet2DiagnosticOpen(keys: string | string[]) {
    return Array.isArray(keys) ? keys.includes('sheet2') : keys === 'sheet2'
  }

  function handleInternalDiagnosticChange(keys: string | string[]) {
    if (isSheet2DiagnosticOpen(keys)) {
      void ensureExactReviewAcceptanceLoaded()
    }
  }

  async function loadRuleSets() {
    const result = await listManualSampleValidationRuleSets()
    if (!result.success || !result.data) {
      ruleSets.value = fallbackRuleSets
      ruleSetDirectoryFallbackActive.value = true
      applyValidationModeEffects(
        normalizeValidationMode(selectedRuleSet.value?.validation_mode || 'customer'),
      )
      return
    }
    const mergedRuleSets = buildRuleSetDirectory(result.data.items || [])
    ruleSets.value = mergedRuleSets.length > 0 ? mergedRuleSets : fallbackRuleSets
    ruleSetDirectoryFallbackActive.value = mergedRuleSets.length === 0
    if (!ruleSets.value.some((item) => item.rule_set_key === selectedRuleSetKey.value)) {
      selectedRuleSetKey.value = LUXIAN_0609_RULE_SET_KEY
    }
    applyValidationModeEffects(
      normalizeValidationMode(selectedRuleSet.value?.validation_mode || 'customer'),
    )
  }

  async function loadLuxian0609RuleCatalog() {
    const result = await listLuxian0609CustomerRules()
    if (!result.success || !result.data) {
      luxian0609RuleCatalog.value = []
      return
    }
    luxian0609RuleCatalog.value = Array.isArray(result.data.rules) ? result.data.rules : []
  }

  async function loadPools(options: { refreshSyncJob?: boolean; loadRecords?: boolean } = {}) {
    const { refreshSyncJob = true, loadRecords: shouldLoadRecords = true } = options
    poolLoading.value = true
    const result = await listManualSamplePools({ page: 1, page_size: 100 })
    if (pageDisposed) return
    poolLoading.value = false
    if (!result.success || !result.data) {
      message.error(result.message || '获取样本池失败')
      return
    }
    pools.value = result.data.items
    const queryPoolId = String(route?.query?.poolId || '').trim()
    if (!initialQueryPoolHandled) {
      initialQueryPoolHandled = true
      if (queryPoolId && pools.value.some((item) => item.id === queryPoolId)) {
        selectedPoolId.value = queryPoolId
      }
    }
    if (selectedPoolId.value && !pools.value.some((item) => item.id === selectedPoolId.value)) {
      selectedPoolId.value = undefined
      clearSelectedRecords()
    }
    if (!selectedPoolId.value && pools.value.length > 0) {
      selectedPoolId.value = pools.value[0].id
    }
    selectedPool.value = pools.value.find((item) => item.id === selectedPoolId.value)
    if (selectedPoolId.value) {
      const reads = await Promise.allSettled([
        refreshSyncJob ? loadLatestSyncJob() : Promise.resolve(),
        shouldLoadRecords ? loadRecords() : Promise.resolve(),
      ])
      if (pageDisposed) return
      if (reads[0].status === 'rejected') message.error('获取同步状态失败，可刷新重试')
      if (reads[1].status === 'rejected') message.error('获取样本明细失败，可刷新重试')
      await openInitialQueryJob()
    }
  }

  async function loadRecords() {
    const requestSequence = ++recordsRequestSequence
    const poolId = selectedPoolId.value
    if (!poolId) {
      itemLoading.value = false
      recordsLoadError.value = ''
      records.value = []
      pagination.value.total = 0
      return
    }
    recordsLoadError.value = ''
    itemLoading.value = true
    let result: Awaited<ReturnType<typeof getManualSamplePoolRecords>>
    try {
      result = await getManualSamplePoolRecords(poolId, {
        coverage_type: filters.value.coverageType || undefined,
        match_status: filters.value.matchStatus || undefined,
        include_in_batch_1: isSyncedOnlyValidationMode.value
          ? undefined
          : filters.value.includeInBatch,
        q: filters.value.query || undefined,
        page: pagination.value.page,
        page_size: pagination.value.pageSize,
      })
    } catch (error: any) {
      if (pageDisposed || requestSequence !== recordsRequestSequence || poolId !== selectedPoolId.value) {
        return
      }
      const errorMessage = error?.message || '获取样本明细失败'
      recordsLoadError.value = errorMessage
      message.error(errorMessage)
      return
    } finally {
      if (!pageDisposed && requestSequence === recordsRequestSequence) itemLoading.value = false
    }
    if (pageDisposed || requestSequence !== recordsRequestSequence || poolId !== selectedPoolId.value) return
    if (!result.success || !result.data) {
      const errorMessage = result.message || '获取样本明细失败'
      recordsLoadError.value = errorMessage
      message.error(errorMessage)
      return
    }
    recordsLoadError.value = ''
    selectedPool.value = result.data.pool
    const focusedRecordId = String(route?.query?.recordId || '').trim()
    records.value = sortManualSampleRecordsForDisplay(
      result.data.items,
      selectedPoolId.value,
      focusedRecordId,
    )
    pagination.value.total = result.data.total
    if (
      focusedRecordId &&
      !initialFocusedRecordSearchHandled.value &&
      !records.value.some((record) => isFocusedRecord(record, focusedRecordId))
    ) {
      initialFocusedRecordSearchHandled.value = true
      filters.value.query = focusedRecordId
      pagination.value.page = 1
      await loadRecords()
      return
    }
    if (selectedRowKeys.value.length) {
      const selectedKeySet = new Set(selectedRowKeys.value)
      const nextMap = new Map(selectedRecordsById.value)
      let updated = false
      for (const record of records.value) {
        if (selectedKeySet.has(record.id)) {
          nextMap.set(record.id, record)
          updated = true
        }
      }
      if (updated) {
        selectedRecordsById.value = nextMap
      }
    }
  }

  function handleSearchRecords() {
    pagination.value.page = 1
    void loadRecords()
  }

  function handleFilterChange() {
    pagination.value.page = 1
    void loadRecords()
  }

  async function openInitialQueryJob() {
    if (initialQueryJobHandled.value) return
    const jobId = String(route?.query?.jobId || '').trim()
    if (!jobId) return
    initialQueryJobHandled.value = true
    message.info('验证任务已创建，正在打开任务进度')
    await openBatchJob(jobId)
  }

  async function handlePoolChange() {
    initialQueryPoolHandled = true
    const currentQueryPoolId = String(route?.query?.poolId || '').trim()
    const nextPoolId = String(selectedPoolId.value || '').trim()
    if (currentQueryPoolId && currentQueryPoolId !== nextPoolId) {
      const nextQuery = { ...(route?.query || {}) }
      if (nextPoolId) {
        nextQuery.poolId = nextPoolId
      } else {
        delete nextQuery.poolId
      }
      void Promise.resolve(router?.replace?.({ query: nextQuery })).catch(() => {})
    }
    pagination.value.page = 1
    clearSelectedRecords()
    selectedPool.value = pools.value.find((item) => item.id === selectedPoolId.value)
    if (importWorkflow.value && importWorkflow.value.poolId !== selectedPoolId.value) {
      importWorkflow.value = null
    }
    await loadLatestSyncJob()
    await loadRecords()
    await restoreCurrentQcTaskForSelectedPool()
  }

  function normalizeValidationMode(mode: string | number): ManualSampleValidationMode {
    const value = String(mode)
    if (value === 'formal_fast_screen_full') return 'formal_fast_screen_full'
    if (value === 'programmatic') return 'programmatic'
    if (value === 'sc') return 'sc'
    return 'customer'
  }

  function applyValidationModeEffects(normalizedMode: ManualSampleValidationMode) {
    const previousMode = selectedValidationMode.value
    selectedValidationMode.value = normalizedMode
    if (normalizedMode === 'programmatic') {
      filters.value.coverageType = 'programmatic'
      filters.value.includeInBatch = false
    } else if (normalizedMode === 'formal_fast_screen_full') {
      filters.value.coverageType = undefined
      filters.value.includeInBatch = false
    } else if (normalizedMode === 'sc' && filters.value.coverageType === 'programmatic') {
      filters.value.coverageType = 'llm_intrinsic'
      filters.value.includeInBatch = true
    } else {
      if (previousMode === 'programmatic' || filters.value.coverageType === 'programmatic') {
        filters.value.coverageType = undefined
      }
      filters.value.includeInBatch = true
    }
  }

  function normalizeLuxianRuleIds(ruleIds: string[]): string[] {
    return Array.from(
      new Set(
        ruleIds
          .map((ruleId) =>
            String(ruleId || '')
              .trim()
              .toUpperCase(),
          )
          .filter((ruleId) => /^LX0609-(?!00)\d{2}-(?!00)\d{2}-(?!00)\d{2}$/u.test(ruleId)),
      ),
    ).sort()
  }

  function resolveLuxianRuleFamilyKey(ruleIds: string[]): string {
    const normalizedRuleIds = normalizeLuxianRuleIds(ruleIds)
    if (!normalizedRuleIds.length) return ''
    const normalizedSet = new Set(normalizedRuleIds)
    const exactFamily = luxianRuleFamilies.value.find(
      (family) =>
        family.ruleIds.length > 0 && family.ruleIds.every((ruleId) => normalizedSet.has(ruleId)),
    )
    if (exactFamily) return exactFamily.key
    return (
      luxianRuleFamilies.value.find((family) =>
        family.ruleIds.some((ruleId) => normalizedSet.has(ruleId)),
      )?.key || ''
    )
  }

  function toggleLuxianRule(ruleId: string) {
    const normalizedRuleId = normalizeLuxianRuleIds([ruleId])[0]
    if (!normalizedRuleId) return
    const current = new Set(selectedLuxianCustomerRuleIds.value)
    if (current.has(normalizedRuleId)) {
      current.delete(normalizedRuleId)
    } else {
      current.add(normalizedRuleId)
    }
    selectedLuxianCustomerRuleIds.value = normalizeLuxianRuleIds([...current])
  }

  function luxianRuleFamilySelectedCount(family: LuxianRuleFamilyView): number {
    const current = new Set(selectedLuxianCustomerRuleIds.value)
    return normalizeLuxianRuleIds(family.ruleIds).filter((ruleId) => current.has(ruleId)).length
  }

  function isLuxianRuleFamilyExpanded(familyKey: string): boolean {
    return expandedLuxianRuleFamilyKeys.value.includes(familyKey)
  }

  function toggleLuxianRuleFamilyExpanded(familyKey: string) {
    if (isLuxianRuleFamilyExpanded(familyKey)) {
      expandedLuxianRuleFamilyKeys.value = expandedLuxianRuleFamilyKeys.value.filter(
        (key) => key !== familyKey,
      )
      return
    }
    expandedLuxianRuleFamilyKeys.value = [...expandedLuxianRuleFamilyKeys.value, familyKey]
  }

  function selectLuxianRuleFamily(ruleIds: string[]) {
    const normalizedRuleIds = normalizeLuxianRuleIds(ruleIds).filter(
      (id) => !acceptanceOnlyRuleIds.value.has(id),
    )
    if (!normalizedRuleIds.length) return
    const current = new Set(selectedLuxianCustomerRuleIds.value)
    if (normalizedRuleIds.every((ruleId) => current.has(ruleId))) {
      normalizedRuleIds.forEach((ruleId) => current.delete(ruleId))
    } else {
      normalizedRuleIds.forEach((ruleId) => current.add(ruleId))
    }
    selectedLuxianCustomerRuleIds.value = normalizeLuxianRuleIds([...current])
  }

  function toggleAllLuxianRuleFamilies() {
    selectedLuxianCustomerRuleIds.value = isAllLuxianRulesSelected.value
      ? []
      : normalizeLuxianRuleIds(defaultLuxianRuleIds.value)
  }

  function clearLuxianRuleScope() {
    selectedLuxianCustomerRuleIds.value = []
  }

  function buildLuxianFamilyRunScopes(ruleIds: string[]): LuxianFamilyRunScope[] {
    const selectedRuleIds = normalizeLuxianRuleIds(ruleIds)
    if (!selectedRuleIds.length) return []
    const selectedSet = new Set(selectedRuleIds)
    const coveredRuleIds = new Set<string>()
    const scopes = luxianRuleFamilies.value
      .map((family) => {
        const familyRuleIds = normalizeLuxianRuleIds(family.ruleIds).filter((ruleId) =>
          selectedSet.has(ruleId),
        )
        familyRuleIds.forEach((ruleId) => coveredRuleIds.add(ruleId))
        return {
          key: family.key,
          name: family.name,
          ruleIds: familyRuleIds,
        }
      })
      .filter((scope) => scope.ruleIds.length > 0)

    const orphanRuleIds = selectedRuleIds.filter((ruleId) => !coveredRuleIds.has(ruleId))
    if (orphanRuleIds.length) {
      scopes.push({
        key: 'other',
        name: '其他质控点',
        ruleIds: orphanRuleIds,
      })
    }
    return scopes
  }

  function shouldRunLuxianFamiliesInParallel(ruleIds: string[]): boolean {
    // 单病历由一个任务内的执行族并发调度，避免再受后台子任务池上限限制。
    return (
      isLuxian0609Mode.value &&
      selectedRecordStats.value.runnableCount !== 1 &&
      buildLuxianFamilyRunScopes(ruleIds).length > 1
    )
  }

  async function handleRuleSetChange(ruleSetKey: string | number) {
    const nextKey = String(ruleSetKey || '').trim() || LUXIAN_0609_RULE_SET_KEY
    selectedRuleSetKey.value = nextKey
    applyValidationModeEffects(
      normalizeValidationMode(selectedRuleSet.value?.validation_mode || 'customer'),
    )
    if (!isLuxian0609Mode.value) {
      clearLuxianRuleScope()
    }
    pagination.value.page = 1
    clearSelectedRecords()
    await loadRecords()
  }

  async function handleValidationModeChange(mode: ManualSampleValidationMode | string | number) {
    const normalizedMode = normalizeValidationMode(mode)
    const matchedRuleSet =
      ruleSets.value.find(
        (item) => item.advanced && normalizeValidationMode(item.validation_mode) === normalizedMode,
      ) ||
      fallbackRuleSets.find(
        (item) => item.advanced && normalizeValidationMode(item.validation_mode) === normalizedMode,
      ) ||
      ruleSets.value.find(
        (item) => normalizeValidationMode(item.validation_mode) === normalizedMode,
      ) ||
      fallbackRuleSets.find(
        (item) => normalizeValidationMode(item.validation_mode) === normalizedMode,
      )
    selectedRuleSetKey.value = matchedRuleSet?.rule_set_key || LUXIAN_0609_RULE_SET_KEY
    await handleRuleSetChange(selectedRuleSetKey.value)
  }

  async function handleMoreActionKey(key: string) {
    if (key === 'import') {
      importModalOpen.value = true
      return
    }
    if (key === 'create-test-record') {
      openTestRecordDrawer()
      return
    }
    if (key === 'refresh') {
      await loadPools()
      return
    }
    if (key === 'sync') {
      await handleSyncPoolRecords()
      return
    }
    if (key === 'sync-by-hospitalization') {
      await openHospitalizationSyncModal()
      return
    }
    if (key === 'match') {
      await handleMatchPool()
      return
    }
    if (key === 'latest') {
      await openLatestJob()
      return
    }
    if (key === 'surgery-catalog') {
      await router.push({ name: 'WorkstationV4SurgeryProcedureCatalog' })
      return
    }
    if (key === 'export-luxian-md') {
      await handleExportLuxianReport('md')
      return
    }
    if (key === 'export-luxian-csv') {
      await handleExportLuxianReport('csv')
      return
    }
    if (key === 'export-luxian-json') {
      await handleExportLuxianReport('json')
      return
    }
    if (key === 'mode-sc-full') {
      await handleRuleSetChange(FORMAL_FAST_SCREEN_FULL_RULE_SET_KEY)
      return
    }
    if (key === 'mode-sc') {
      await handleValidationModeChange('sc')
      return
    }
    if (key === 'mode-programmatic') {
      await handleValidationModeChange('programmatic')
      return
    }
    if (key === 'mode-legacy-customer') {
      selectedRuleSetKey.value = LEGACY_CUSTOMER_RULE_SET_KEY
      await handleRuleSetChange(selectedRuleSetKey.value)
      return
    }
    if (key === 'toggle-internal-diagnostic') {
      toggleInternalDiagnostic()
    }
  }

  async function handleExportLuxianReport(format: 'md' | 'csv' | 'json') {
    const result = await exportLuxian0609EvaluationReport(format)
    if (!result.success || !result.data) {
      message.error(result.message || '导出泸县0609质控点评估报告失败')
      return
    }
    const blob = new Blob([result.data], {
      type:
        format === 'json'
          ? 'application/json;charset=utf-8'
          : format === 'csv'
            ? 'text/csv;charset=utf-8'
            : 'text/markdown;charset=utf-8',
    })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `泸县0609质控点评估报告.${format}`
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    URL.revokeObjectURL(url)
    message.success('泸县0609质控点评估报告已导出')
  }

  function resetFilters() {
    filters.value = {
      query: '',
      coverageType: undefined,
      matchStatus: undefined,
      includeInBatch: !isSyncedOnlyValidationMode.value,
    }
    pagination.value.page = 1
    clearSelectedRecords()
    loadRecords()
  }

  function resetImportForm() {
    importModalOpen.value = false
    importForm.value = {
      poolName: '',
      description: '',
    }
    importFileList.value = []
  }

  const handleImportFileSelect: UploadProps['beforeUpload'] = (file) => {
    importFileList.value = [
      {
        uid: file.uid,
        name: file.name,
        status: 'done',
        size: file.size,
        type: file.type,
        originFileObj: file,
      },
    ]
    return false
  }

  async function handleImportPool() {
    const poolName = importForm.value.poolName.trim()
    const file = importFileList.value[0]?.originFileObj
    if (!poolName) {
      message.warning('请先填写样本池名称')
      return
    }
    if (!file) {
      message.warning('请先上传 Excel 模板')
      return
    }
    importingPool.value = true
    const result = await importManualSamplePoolByUpload({
      pool_name: poolName,
      description: importForm.value.description.trim(),
      scene: 'running',
      file,
    })
    importingPool.value = false
    if (!result.success || !result.data) {
      message.error(result.message || '导入客户样本模板失败')
      return
    }
    initialQueryPoolHandled = true
    selectedPoolId.value = result.data.id
    importWorkflow.value = {
      poolId: result.data.id,
      poolName: result.data.name || poolName,
      importedRows: Number(result.data.imported_rows || 0),
      matching: true,
      matched: 0,
      ambiguous: 0,
      unmatched: 0,
      status: 'matching',
      message: '已导入样本 ID，正在自动匹配源库病历...',
    }
    resetImportForm()
    message.success(`导入成功，共写入 ${result.data.imported_rows} 条样本，正在匹配源库病历`)
    await loadPools()
    await runPoolMatch({ source: 'import' })
  }

  async function handleDownloadTemplate() {
    const XLSX = await import('xlsx')
    const workbook = XLSX.utils.book_new()
    const worksheet = XLSX.utils.aoa_to_sheet([
      ['就诊ID', '住院流水号', '病案号', '患者姓名', '备注'],
      ['1870471', 'IP0000135258', '362948', '蒲云鹏', '示例：优先填写就诊ID'],
      ['1430048', '', '', '', '没有住院流水号/病案号时，可只填就诊ID'],
    ])
    worksheet['!cols'] = [{ wch: 18 }, { wch: 20 }, { wch: 16 }, { wch: 14 }, { wch: 34 }]
    XLSX.utils.book_append_sheet(workbook, worksheet, '样本ID')

    const instructionSheet = XLSX.utils.aoa_to_sheet([
      ['字段', '是否必填', '说明'],
      ['就诊ID', '推荐必填', '最可靠的匹配字段，对应源库 visit_id。'],
      ['住院流水号', '可选', '对应源库 inpat_no，例如 IP0000135258。'],
      ['病案号', '可选', '对应源库 mr_no，例如 362948。'],
      ['患者姓名', '可选', '只用于辅助确认，不作为唯一匹配键。'],
      ['备注', '可选', '客户自定义来源或批次说明。'],
    ])
    instructionSheet['!cols'] = [{ wch: 16 }, { wch: 12 }, { wch: 48 }]
    XLSX.utils.book_append_sheet(workbook, instructionSheet, '填写说明')
    XLSX.writeFile(workbook, '客户样本导入模板.xlsx')
  }

  function formatMatchSummary(matched: number, ambiguous: number, unmatched: number) {
    return `匹配 ${matched} 份，待人工确认 ${ambiguous} 份，未找到 ${unmatched} 份`
  }

  async function runPoolMatch(options: { source: 'import' | 'manual' | 'workflow' }) {
    void options
    if (!selectedPoolId.value) return
    matchLoading.value = true
    if (importWorkflow.value && importWorkflow.value.poolId === selectedPoolId.value) {
      importWorkflow.value = {
        ...importWorkflow.value,
        matching: true,
        status: 'matching',
        message: '正在按就诊ID、住院号、病案号匹配源库病历...',
      }
    }
    const result = await matchManualSamplePool(selectedPoolId.value)
    matchLoading.value = false
    if (!result.success) {
      if (importWorkflow.value && importWorkflow.value.poolId === selectedPoolId.value) {
        importWorkflow.value = {
          ...importWorkflow.value,
          matching: false,
          status: 'match_failed',
          message: result.message || '病历匹配失败，请检查源库连接或稍后重试。',
        }
      }
      message.error(result.message || '执行病历匹配失败')
      return
    }
    const matched = Number(result.data?.matched ?? 0)
    const ambiguous = Number(result.data?.ambiguous ?? 0)
    const unmatched = Number(result.data?.unmatched ?? 0)
    const summary = formatMatchSummary(matched, ambiguous, unmatched)
    if (importWorkflow.value && importWorkflow.value.poolId === selectedPoolId.value) {
      importWorkflow.value = {
        ...importWorkflow.value,
        matching: false,
        matched,
        ambiguous,
        unmatched,
        status: matched > 0 ? 'matched' : 'no_match',
        message:
          matched > 0
            ? '已匹配到源库病历，可以开始同步病历文书。'
            : '未匹配到病历，请检查 ID 类型或医院数据源配置。',
      }
    }
    if (matched > 0) {
      message.success(summary)
    } else {
      message.warning(`${summary}。未匹配到病历，请检查 ID 类型或医院数据源配置。`)
    }
    await loadPools()
  }

  async function handleMatchPool() {
    await runPoolMatch({ source: 'manual' })
  }

  async function handleSyncPoolRecords() {
    if (!selectedPoolId.value) return
    syncLoading.value = true
    if (importWorkflow.value && importWorkflow.value.poolId === selectedPoolId.value) {
      importWorkflow.value = {
        ...importWorkflow.value,
        status: 'syncing',
        message: '同步任务已创建后会在下方展示进度。',
      }
    }
    const limitToIntrinsic = !isSyncedOnlyValidationMode.value
    const result = await syncManualSamplePoolRecords(selectedPoolId.value, {
      only_intrinsic: limitToIntrinsic,
      include_in_batch_1: limitToIntrinsic,
    })
    syncLoading.value = false
    if (!result.success || !result.data) {
      if (importWorkflow.value && importWorkflow.value.poolId === selectedPoolId.value) {
        importWorkflow.value = {
          ...importWorkflow.value,
          status: importWorkflow.value.matched > 0 ? 'matched' : 'no_match',
          message: result.message || '同步任务创建失败，请检查源库连接或稍后重试。',
        }
      }
      message.error(result.message || '同步样本病历失败')
      return
    }
    if (importWorkflow.value && importWorkflow.value.poolId === selectedPoolId.value) {
      importWorkflow.value = {
        ...importWorkflow.value,
        status: 'syncing',
        message: '同步任务已创建，请在下方查看进度。',
      }
    }
    message.success('样本病历同步任务已创建')
    await openSyncJob(result.data.job_id)
  }

  function openSyncDetailDrawer() {
    if (!syncJobDetail.value) return
    syncDetailDrawerOpen.value = true
  }

  function dismissSyncStatusBar() {
    const jobId = String(syncJobDetail.value?.id || '')
    if (!jobId || isSyncJobRunning(syncJobDetail.value?.status)) return
    dismissedSyncJobId.value = jobId
  }

  async function handleRetrySync() {
    if (!syncJobDetail.value || syncLoading.value) return
    syncDetailDrawerOpen.value = false
    const summary = syncJobDetail.value.summary || {}
    if (summary.hospitalization_scope || summary.admission_filter) {
      await openHospitalizationSyncModal()
      return
    }
    await handleSyncPoolRecords()
  }

  async function handleRunPool() {
    if (initialConfigLoading.value || initialConfigFailed.value) return
    if (runLoading.value) return
    if (!selectedPoolId.value) return
    const {
      selectedCount,
      runnableCount,
      blockedCount,
      runnableRecordRefs,
      runnableRecordRefKeys,
      runnableSampleItemIds,
    } = selectedRecordStats.value
    if (requiresSelectedRecords.value && selectedCount === 0) {
      message.warning('请先选择要质控的病历')
      return
    }
    if (selectedCount > 0 && blockedCount > 0) {
      message.warning(selectedRecordBlockerMessage())
      return
    }
    if (selectedCount > 0 && runnableCount === 0) {
      message.warning(selectedRecordNotRunnableMessage())
      return
    }
    const runKey = buildRunSubmissionKey(
      selectedPoolId.value,
      selectedRuleSetPayloadKey.value,
      selectedValidationMode.value,
      runnableRecordRefKeys,
      isLuxian0609Mode.value ? selectedLuxianCustomerRuleIds.value : [],
    )
    const now = Date.now()
    if (
      lastRunSubmission.value?.key === runKey &&
      now - lastRunSubmission.value.startedAt < RUN_DUPLICATE_GUARD_MS
    ) {
      const reusableJobId = lastRunSubmission.value.jobId || lastRunSubmission.value.jobIds?.[0]
      if (reusableJobId) {
        message.info('任务已创建，正在执行质控')
        await trackCurrentQcTask(reusableJobId)
      } else {
        message.info('正式84条质控任务已提交，正在准备执行')
      }
      return
    }
    runLoading.value = true
    lastRunSubmission.value = {
      key: runKey,
      startedAt: now,
    }
    const creatingMessage = isLuxian0609Mode.value
      ? '正在创建泸县0609验证任务...'
      : isLuxian0916Mode.value
        ? '正在创建Luxian0916验证任务...'
        : isFormalFastScreenMode.value
          ? '正式84条质控任务已提交，正在准备执行'
          : '正在创建样本验证任务...'
    const hideLoading = message.loading({
      content: creatingMessage,
      key: runKey,
      duration: 0,
    })
    let loadingResolved = false
    const clearLoadingToast = () => {
      if (loadingResolved) return
      loadingResolved = true
      if (typeof hideLoading === 'function') {
        hideLoading()
      }
      message.destroy(runKey)
    }
    try {
      const runPayload: SamplePoolRunPayload = {
        max_parallel_records: runOptions.value.maxParallelRecords,
        validation_mode: selectedValidationMode.value,
        rule_set_key: selectedRuleSetPayloadKey.value,
      }
      if (selectedCount > 0) {
        runPayload.record_refs = runnableRecordRefs
        runPayload.sample_item_ids = runnableSampleItemIds
      }
      if (isLuxian0609Mode.value && selectedLuxianCustomerRuleIds.value.length) {
        runPayload.selected_rule_ids = selectedLuxianCustomerRuleIds.value
      }
      if (shouldRunLuxianFamiliesInParallel(selectedLuxianCustomerRuleIds.value)) {
        const familySucceeded = await runLuxianFamilyScopedJobs({
          runKey,
          startedAt: now,
          basePayload: runPayload,
          clearLoadingToast,
        })
        if (familySucceeded) {
          loadingResolved = true
        }
        return
      }
      const result = await runManualSamplePool(
        selectedPoolId.value,
        runPayload,
        requiresSelectedRecords.value ? { timeout: SAMPLE_RULE_SET_RUN_TIMEOUT_MS } : undefined,
      )
      if (!result.success || !result.data) {
        if (
          requiresSelectedRecords.value &&
          (result.errorType === 'timeout' || result.errorType === 'network')
        ) {
          message.info('请求等待较久，正在确认后台任务状态')
          const recovered = await recoverRunAfterSlowRequest({
            poolId: selectedPoolId.value,
            recordRefs: runnableRecordRefs,
            startedAt: now,
            previousJobId: selectedPool.value?.latest_job_id,
            runKey,
            ruleSetKey: selectedRuleSetPayloadKey.value,
            selectedRuleIds: isLuxian0609Mode.value ? selectedLuxianCustomerRuleIds.value : [],
          })
          if (recovered) {
            loadingResolved = true
            return
          }
        }
        clearLoadingToast()
        if (lastRunSubmission.value?.key === runKey && !lastRunSubmission.value.jobId) {
          lastRunSubmission.value = undefined
        }
        message.error(result.message || '创建样本验证任务失败')
        return
      }
      runLoading.value = false
      lastRunSubmission.value = {
        key: runKey,
        startedAt: now,
        jobId: result.data.job_id,
      }
      const ruleSetName = String(
        result.data.rule_set_name || validationModeLabel(selectedValidationMode.value),
      ).trim()
      const ruleSetKey = String(result.data.rule_set_key || '').trim()
      const ruleSetDisplay = ruleSetKey ? `${ruleSetKey} / ${ruleSetName}` : ruleSetName
      loadingResolved = true
      message.success({
        content: `任务已创建，正在打开进度。${ruleSetDisplay}，覆盖 ${result.data.sample_item_count} 条样本 / ${result.data.record_count} 份病历 / ${result.data.rule_count} 条规则，并发 ${runOptions.value.maxParallelRecords} 份病历`,
        key: runKey,
        duration: 3,
      })
      clearSelectedRecords()
      await trackCurrentQcTask(result.data.job_id)
      void loadPools()
    } catch (error: any) {
      clearLoadingToast()
      if (lastRunSubmission.value?.key === runKey && !lastRunSubmission.value.jobId) {
        lastRunSubmission.value = undefined
      }
      message.error(error?.message || '创建样本验证任务失败')
    } finally {
      runLoading.value = false
      clearLoadingToast()
    }
  }

  async function runLuxianFamilyScopedJobs(options: {
    runKey: string
    startedAt: number
    basePayload: SamplePoolRunPayload
    clearLoadingToast?: () => void
  }): Promise<boolean> {
    const clearToast = () => {
      if (options.clearLoadingToast) {
        options.clearLoadingToast()
      } else {
        message.destroy(options.runKey)
      }
    }
    try {
      const familyScopes = buildLuxianFamilyRunScopes(selectedLuxianCustomerRuleIds.value)
      const scopedPayload: SamplePoolRunPayload = {
        ...options.basePayload,
        group_by_luxian_family: true,
        selected_rule_ids: selectedLuxianCustomerRuleIds.value,
      }
      const result = await runManualSamplePool(
        selectedPoolId.value,
        scopedPayload,
        requiresSelectedRecords.value ? { timeout: SAMPLE_RULE_SET_RUN_TIMEOUT_MS } : undefined,
      )
      if (!result.success || !result.data) {
        clearToast()
        if (lastRunSubmission.value?.key === options.runKey && !lastRunSubmission.value.jobId) {
          lastRunSubmission.value = undefined
        }
        message.error(result.message || '创建泸县0609总任务失败')
        return false
      }

      runLoading.value = false
      const jobId = String(result.data.job_id || '').trim()
      const childJobIds = Array.isArray(result.data.child_job_ids)
        ? result.data.child_job_ids.map((item) => String(item)).filter(Boolean)
        : []
      lastRunSubmission.value = {
        key: options.runKey,
        startedAt: options.startedAt,
        jobId,
        jobIds: [jobId, ...childJobIds],
      }
      message.success({
        content: `已创建泸县0609总任务，${familyScopes.length} 个质控族已并发入队`,
        key: options.runKey,
        duration: 4,
      })
      clearSelectedRecords()
      await trackCurrentQcTask(jobId)
      void loadPools()
      return true
    } catch (error: any) {
      clearToast()
      if (lastRunSubmission.value?.key === options.runKey && !lastRunSubmission.value.jobId) {
        lastRunSubmission.value = undefined
      }
      message.error(error?.message || '创建泸县0609总任务失败')
      return false
    } finally {
      runLoading.value = false
    }
  }

  function buildRunSubmissionKey(
    poolId: string,
    ruleSetKey: string,
    validationMode: ManualSampleValidationMode,
    recordRefKeys: string[],
    selectedRuleIds: string[] = [],
  ): string {
    const normalizedRecordRefKeys = recordRefKeys.map((item) => String(item)).sort()
    const normalizedRuleIds = normalizeLuxianRuleIds(selectedRuleIds)
    return [
      poolId,
      ruleSetKey || '-',
      validationMode,
      normalizedRecordRefKeys.join(',') || 'all',
      normalizedRuleIds.join(',') || 'full',
    ].join('|')
  }

  function isCloseToRunStart(createdAt: string | undefined, startedAt: number): boolean {
    if (!createdAt) return true
    const createdTime = new Date(createdAt).getTime()
    if (Number.isNaN(createdTime)) return false
    return Math.abs(createdTime - startedAt) <= 5 * 60 * 1000
  }

  function isSameRecordScope(
    job: SichuanBatchJob,
    recordRefs: NonNullable<SamplePoolRunPayload['record_refs']>,
  ): boolean {
    if (!recordRefs.length) return false
    const filters = job.filters && typeof job.filters === 'object' ? job.filters : {}
    if (!Array.isArray(filters.record_refs)) return false
    const actualRefs = filters.record_refs.map((item) => {
      if (!item || typeof item !== 'object') return null
      const mapping = item as Record<string, unknown>
      const instituteId = String(mapping.institute_id || '').trim()
      const patientId = String(mapping.patient_id || '').trim()
      const visitId = String(mapping.visit_id || '').trim()
      if (!instituteId || !patientId || !visitId) return null
      return { institute_id: instituteId, patient_id: patientId, visit_id: visitId }
    })
    if (actualRefs.some((item) => item === null)) return false
    const expectedKeys = recordRefs.map((item) => recordRefKey(item)).sort()
    const actualKeys = actualRefs
      .filter((item): item is NonNullable<typeof item> => Boolean(item))
      .map((item) => recordRefKey(item))
      .sort()
    if (new Set(actualKeys).size !== actualKeys.length) return false
    return expectedKeys.join('|') === actualKeys.join('|')
  }

  function resolveRecordResultFocus(record: ManualSamplePoolRecord) {
    return {
      visitId: String(record.matched_visit_id || '').trim(),
      instituteId: String(record.matched_institute_id || '').trim(),
      patientId: String(record.matched_patient_id || '').trim(),
      recordId: resolveRecordIdentifier(record),
      patientSex: record.patient_sex,
      patientAge: Number(record.patient_age) || undefined,
      patientName: resolveRecordPatientName(record) === '-' ? '' : resolveRecordPatientName(record),
      admissionTime: formatRecordDateTime(record.admission_time),
      dischargeTime: formatRecordDateTime(record.discharge_time),
      label: [
        resolveRecordPatientName(record) === '-' ? '' : resolveRecordPatientName(record),
        record.department || '',
        resolveRecordIdentifier(record),
      ]
        .filter(Boolean)
        .join(' · '),
    }
  }

  async function openRecordLatestBatchJob(record: ManualSamplePoolRecord) {
    const focus = resolveRecordResultFocus(record)
    if (!focus.visitId) {
      message.warning('这份病历尚未匹配源库，暂无可查看的质控结果')
      return
    }
    openRecordResultComparison(focus, record)
  }

  async function loadSourceBaselineForCopyDiff(
    generation: number,
    meta: ExtractedDeepCloneCopyMeta,
    baseContext: CopyDiffContext,
  ) {
    try {
      let instituteId = meta.sourceInstituteId
      let patientId = meta.sourcePatientId
      let visitId = meta.sourceVisitId
      let sourceRecordLabel = meta.sourceRecordLabel

      if (!instituteId || !patientId || !visitId) {
        const sourceRowId = resolveSourceSampleRowIdForLookup(meta)
        if (meta.sourcePoolId && sourceRowId) {
          // 严格按已保存的来源样本行 ID 唯一定位（不排除首批样本，不使用住院号模糊搜索或首条兜底）
          const lookup = await getManualSamplePoolItems(meta.sourcePoolId, {
            item_id: sourceRowId,
            page: 1,
            page_size: 2,
          })
          if (
            pageDisposed ||
            generation !== copyDiffBaselineGeneration ||
            !recordResultComparisonOpen.value
          ) {
            return
          }
          const verified = lookup.success
            ? verifyUniqueSourceBaselineItem(meta, sourceRowId, lookup.data?.items)
            : null
          if (verified) {
            instituteId = verified.instituteId
            patientId = verified.patientId
            visitId = verified.visitId
            sourceRecordLabel = verified.sourceRecordLabel
          } else {
            instituteId = ''
            patientId = ''
            visitId = ''
          }
        } else {
          instituteId = ''
          patientId = ''
          visitId = ''
        }
      }

      if (!instituteId || !patientId || !visitId) {
        if (
          pageDisposed ||
          generation !== copyDiffBaselineGeneration ||
          !recordResultComparisonOpen.value
        ) {
          return
        }
        activeCopyDiffContext.value = {
          ...baseContext,
          sourceRecordLabel,
          sourceResults: null,
          sourceBaselineLoading: false,
          sourceBaselineError: '未能按原样本行唯一确认原病历坐标，仅展示深拷贝与差量回执',
        }
        return
      }

      const baseline = await getLatestLuxian0609RecordResult({
        instituteId,
        patientId,
        visitId,
      })
      if (
        pageDisposed ||
        generation !== copyDiffBaselineGeneration ||
        !recordResultComparisonOpen.value
      ) {
        return
      }
      if (!baseline.success || !baseline.data) {
        activeCopyDiffContext.value = {
          ...baseContext,
          sourceRecordLabel,
          sourceResults: null,
          sourceBaselineLoading: false,
          sourceBaselineError: baseline.message || '原病历质控基线读取失败，仅展示深拷贝与差量回执',
        }
        return
      }
      if (baseline.data.state !== 'ready') {
        activeCopyDiffContext.value = {
          ...baseContext,
          sourceRecordLabel,
          sourceResults: null,
          sourceBaselineLoading: false,
          sourceBaselineError: '原病历暂无已保存的质控基线结果，仅展示深拷贝与差量回执',
        }
        return
      }
      activeCopyDiffContext.value = {
        ...baseContext,
        sourceRecordLabel,
        sourceResults: baseline.data.items || [],
        sourceBaselineLoading: false,
        sourceBaselineError: null,
      }
    } catch {
      if (
        pageDisposed ||
        generation !== copyDiffBaselineGeneration ||
        !recordResultComparisonOpen.value
      ) {
        return
      }
      activeCopyDiffContext.value = {
        ...baseContext,
        sourceResults: null,
        sourceBaselineLoading: false,
        sourceBaselineError: '原病历质控基线读取异常，仅展示深拷贝与差量回执',
      }
    }
  }

  function openRecordResultComparison(
    focus: NonNullable<typeof recordResultComparisonFocus.value>,
    sourceRecordCandidate?: ManualSamplePoolRecord | null,
  ) {
    const generation = ++copyDiffBaselineGeneration
    const matchedRecord =
      sourceRecordCandidate ||
      records.value.find(
        (item) =>
          item.matched_visit_id === focus.visitId &&
          (!focus.instituteId || item.matched_institute_id === focus.instituteId),
      ) ||
      null
    const copyMeta = extractDeepCloneCopyMeta(
      matchedRecord,
      recentDeepCloneMetaByVisitId.get(focus.visitId) || null,
    )

    if (!copyMeta) {
      activeCopyDiffContext.value = null
      recordResultComparisonFocus.value = focus
      recordResultComparisonOpen.value = true
      return
    }

    const baseContext: CopyDiffContext = {
      cloneMode: copyMeta.cloneMode,
      sourceRecordLabel: copyMeta.sourceRecordLabel || undefined,
      sourceVisitId: copyMeta.sourceVisitId || undefined,
      tablesCopiedCount: copyMeta.tablesCopiedCount,
      rowsCopiedCount: copyMeta.rowsCopiedCount,
      diffReceipt: copyMeta.diffReceipt,
      sourceResults: null,
      sourceBaselineLoading: false,
      sourceBaselineError: null,
    }
    const canFetchBaseline = Boolean(
      (copyMeta.sourceInstituteId && copyMeta.sourcePatientId && copyMeta.sourceVisitId) ||
        (copyMeta.sourcePoolId && Boolean(resolveSourceSampleRowIdForLookup(copyMeta))),
    )

    activeCopyDiffContext.value = canFetchBaseline
      ? { ...baseContext, sourceBaselineLoading: true }
      : {
          ...baseContext,
          sourceBaselineError: '未能按原样本行唯一确认原病历坐标，仅展示深拷贝与差量回执',
        }
    recordResultComparisonFocus.value = focus
    recordResultComparisonOpen.value = true

    if (canFetchBaseline) {
      void loadSourceBaselineForCopyDiff(generation, copyMeta, baseContext)
    }
  }

  function closeRecordResultComparison() {
    copyDiffBaselineGeneration += 1
    recordResultComparisonOpen.value = false
    recordResultComparisonFocus.value = null
    activeCopyDiffContext.value = null
  }

  function isSameLuxianRuleScope(job: SichuanBatchJob, selectedRuleIds: string[]): boolean {
    const expected = normalizeLuxianRuleIds(selectedRuleIds)
    const filters = job.filters && typeof job.filters === 'object' ? job.filters : {}
    const actual = normalizeLuxianRuleIds(
      Array.isArray(filters.selected_rule_ids)
        ? filters.selected_rule_ids.map((item) => String(item))
        : [],
    )
    if (!expected.length) {
      return actual.length === 0
    }
    return expected.join('|') === actual.join('|')
  }

  function isRecoverableRunJob(
    job: SichuanBatchJob,
    recordRefs: NonNullable<SamplePoolRunPayload['record_refs']>,
    startedAt: number,
    ruleSetKey = FORMAL_FAST_SCREEN_FULL_RULE_SET_KEY,
    selectedRuleIds: string[] = [],
  ): boolean {
    return (
      job.rule_set_key === ruleSetKey &&
      isSameRecordScope(job, recordRefs) &&
      isSameLuxianRuleScope(job, selectedRuleIds) &&
      isCloseToRunStart(job.created_at, startedAt)
    )
  }

  async function recoverRunAfterSlowRequest(options: {
    poolId: string
    recordRefs: NonNullable<SamplePoolRunPayload['record_refs']>
    startedAt: number
    previousJobId?: string
    runKey: string
    ruleSetKey: string
    selectedRuleIds?: string[]
  }): Promise<boolean> {
    await loadPools()
    const refreshedPool = pools.value.find((item) => item.id === options.poolId)
    const latestJobId = refreshedPool?.latest_job_id
    if (!latestJobId || latestJobId === options.previousJobId) {
      return false
    }
    const jobResult = await getSichuanWorkspaceBatchJob(latestJobId)
    if (!jobResult.success || !jobResult.data) {
      return false
    }
    if (
      !isRecoverableRunJob(
        jobResult.data,
        options.recordRefs,
        options.startedAt,
        options.ruleSetKey,
        options.selectedRuleIds || [],
      )
    ) {
      return false
    }
    lastRunSubmission.value = {
      key: options.runKey,
      startedAt: options.startedAt,
      jobId: latestJobId,
    }
    message.success({
      content: '任务已创建，正在执行质控',
      key: options.runKey,
      duration: 3,
    })
    await trackCurrentQcTask(latestJobId)
    return true
  }

  async function openLatestJob() {
    if (!selectedPool.value?.latest_job_id) return
    await openBatchJob(selectedPool.value.latest_job_id)
  }

  function updateCurrentQcTask(job: SichuanBatchJob) {
    if (!currentQcTask.value || currentQcTask.value.id === job.id) {
      currentQcTask.value = job
    }
  }

  function applyTerminalBatchJobStatus(jobId: string, jobStatus?: string): boolean {
    const terminalStatus = resolveTerminalBatchJobStatus(jobStatus)
    if (!terminalStatus) return false

    if (currentQcTask.value?.id === jobId) {
      currentQcTask.value = { ...currentQcTask.value, status: terminalStatus }
    }
    if (batchJobDetail.value?.id === jobId) {
      batchJobDetail.value = { ...batchJobDetail.value, status: terminalStatus }
    }
    luxianChildFullDetailCache.delete(jobId)
    let updatedPool: ManualSamplePool | undefined
    pools.value = pools.value.map((pool) => {
      if (pool.latest_job_id !== jobId) return pool
      updatedPool = { ...pool, latest_job_status: terminalStatus }
      return updatedPool
    })
    if (selectedPool.value?.latest_job_id === jobId) {
      selectedPool.value = updatedPool || {
        ...selectedPool.value,
        latest_job_status: terminalStatus,
      }
    }
    return true
  }

  /**
   * 处理轮询读取失败，返回是否应停止轮询。
   * 临时失败保留最后一次权威状态并继续重试；确定性失败（如 409 结果交付不完整）
   * 或连续失败达到上限时停止，避免对同一任务无限重复请求。
   */
  function handleBatchJobReadFailure(
    jobId: string,
    result: { message?: string; status?: number; jobStatus?: string },
    consecutiveFailures: number,
  ): boolean {
    const decision = decidePollReadFailure(result.status, consecutiveFailures, result.jobStatus)
    // 临时失败静默重试（沿用原行为），只在停止轮询时提示一次
    if (decision === 'retry') return false
    const messageText = String(result.message || '获取质控任务失败').trim()
    message.error({
      key: `task-read-${jobId}`,
      content: pollReadFailureMessage(decision, messageText),
      duration: 8,
    })
    return true
  }

  async function trackCurrentQcTask(jobId: string, options: { showError?: boolean } = {}) {
    const normalizedJobId = String(jobId || '').trim()
    const generation = ++currentQcTaskGeneration
    stopCurrentQcTaskPolling()
    if (!normalizedJobId) {
      currentQcTask.value = null
      currentQcTaskLoading.value = false
      return
    }
    if (currentQcTask.value?.id !== normalizedJobId) {
      currentQcTask.value = null
    }
    currentQcTaskLoading.value = true
    try {
      const result = await getSichuanWorkspaceBatchJob(normalizedJobId)
      if (pageDisposed || generation !== currentQcTaskGeneration) return
      if (!result.success || !result.data) {
        if (!applyTerminalBatchJobStatus(normalizedJobId, result.jobStatus)) {
          currentQcTask.value = null
        }
        if (options.showError) {
          message.error(result.message || '获取当前质控任务失败')
        }
        return
      }
      currentQcTask.value = result.data
      if (isBatchJobRunning(result.data) && !batchResultOpen.value && !luxianAggregateOpen.value) {
        startCurrentQcTaskPolling(normalizedJobId, generation)
      }
    } finally {
      if (!pageDisposed && generation === currentQcTaskGeneration) {
        currentQcTaskLoading.value = false
      }
    }
  }

  async function restoreCurrentQcTaskForSelectedPool() {
    await trackCurrentQcTask(String(selectedPool.value?.latest_job_id || ''))
  }

  function openTaskHistoryPage() {
    void router.push({ name: 'WorkstationV4CustomerSampleValidationTasks' })
  }

  async function handleReviewCurrentTask(jobId: string) {
    const job = currentQcTask.value
    if (!job || job.id !== jobId) return
    await handleReviewTaskHistoryJob(job)
  }

  function handleExportCurrentTask(jobId: string) {
    const job = currentQcTask.value
    if (!job || job.id !== jobId) return
    handleExportTaskHistoryJob(job)
  }

  function resolveLuxianFamilyFromChildJob(
    job: SichuanBatchJob,
    fallbackIndex = 0,
  ): LuxianFamilyRunScope {
    const filters = job.filters && typeof job.filters === 'object' ? job.filters : {}
    const ruleIds = normalizeLuxianRuleIds(
      Array.isArray(filters.scoped_customer_rule_ids)
        ? filters.scoped_customer_rule_ids.map((item) => String(item))
        : Array.isArray(filters.selected_rule_ids)
          ? filters.selected_rule_ids.map((item) => String(item))
          : [],
    )
    const familyKey = String(
      job.family_key || filters.family_key || `family-${fallbackIndex + 1}`,
    ).trim()
    const familyName = String(
      job.family_name || filters.family_name || `质控族 ${fallbackIndex + 1}`,
    ).trim()
    return {
      key: familyKey,
      name: familyName,
      ruleIds,
    }
  }

  function extractChildJobErrorMessage(job?: SichuanBatchJob): string {
    if (!job) return ''
    const direct = String(job.error_message || '').trim()
    if (direct) return direct
    const summary =
      job.summary && typeof job.summary === 'object'
        ? (job.summary as unknown as Record<string, unknown>)
        : undefined
    const executionError =
      summary && typeof summary.execution_error === 'object' && summary.execution_error !== null
        ? (summary.execution_error as Record<string, unknown>)
        : undefined
    return String(executionError?.message || executionError?.detail || '').trim()
  }

  function mergeLuxianFamilyScope(
    resolved: LuxianFamilyRunScope,
    existing?: LuxianFamilyRunScope,
  ): LuxianFamilyRunScope {
    if (!existing) return resolved
    const isFallbackKey = /^family-\d+$/.test(resolved.key)
    const isFallbackName = /^质控族 \d+$/.test(resolved.name)
    return {
      key: isFallbackKey && existing.key ? existing.key : resolved.key,
      name: isFallbackName && existing.name ? existing.name : resolved.name,
      ruleIds: resolved.ruleIds.length > 0 ? resolved.ruleIds : existing.ruleIds,
    }
  }

  function buildLuxianAggregateJobsFromParentJob(
    parentJob: SichuanBatchJob,
    existingJobs: LuxianAggregateJob[] = [],
  ): LuxianAggregateJob[] {
    const existingById = new Map(
      existingJobs.filter((item) => item.jobId).map((item) => [item.jobId, item]),
    )
    const childJobs = Array.isArray(parentJob.child_jobs)
      ? parentJob.child_jobs
      : Array.isArray(parentJob.children)
        ? parentJob.children
        : []
    if (childJobs.length > 0) {
      return childJobs
        .map((childJob, index) => {
          const jobId = String(childJob.id || '').trim()
          const existing = existingById.get(jobId)
          return {
            family: mergeLuxianFamilyScope(
              resolveLuxianFamilyFromChildJob(childJob, index),
              existing?.family,
            ),
            jobId,
            status: childJob.status,
            detail: childJob,
            errorMessage: extractChildJobErrorMessage(childJob),
          }
        })
        .filter((item) => item.jobId)
    }
    if (existingJobs.length > 0) {
      return existingJobs
    }
    const filters =
      parentJob.filters && typeof parentJob.filters === 'object' ? parentJob.filters : {}
    const familyScopes = Array.isArray(filters.family_scopes)
      ? (filters.family_scopes as Array<Record<string, unknown>>)
      : []
    const childJobIds = Array.isArray(parentJob.child_job_ids)
      ? parentJob.child_job_ids.map((item) => String(item)).filter(Boolean)
      : []
    return childJobIds.map((jobId, index) => {
      const familyScope = familyScopes[index] || {}
      return {
        family: {
          key: String(familyScope.key || `family-${index + 1}`),
          name: String(familyScope.name || `质控族 ${index + 1}`),
          ruleIds: normalizeLuxianRuleIds(
            Array.isArray(familyScope.rule_ids)
              ? familyScope.rule_ids.map((item) => String(item))
              : [],
          ),
        },
        jobId,
        status: 'queued' as SichuanBatchJobStatus,
      }
    })
  }

  async function openLuxianAggregateParentJob(
    parentJobId: string,
    initialRunResult?: ManualSamplePoolRunResult,
  ) {
    if (pageDisposed) return
    const generation = ++luxianAggregateGeneration
    stopCurrentQcTaskPolling()
    stopLuxianAggregatePolling()
    luxianAggregateParentJobId.value = parentJobId
    luxianAggregateErrorMessage.value = ''
    luxianAggregatePollReadFailures = 0
    luxianAggregateChildReadFailures.clear()
    luxianAggregateChildReadStopped.clear()
    if (Array.isArray(initialRunResult?.child_jobs) && initialRunResult.child_jobs.length > 0) {
      luxianAggregateJobs.value = buildLuxianAggregateJobsFromParentJob({
        id: parentJobId,
        status: 'queued',
        scope: 'all',
        rule_code: '',
        rule_name: '',
        filters: {
          family_scopes: initialRunResult.family_scopes || [],
        },
        child_job_ids: initialRunResult.child_job_ids || [],
        child_jobs: initialRunResult.child_jobs,
      })
    } else {
      luxianAggregateJobs.value = (initialRunResult?.child_job_ids || []).map((jobId, index) => {
        const familyScope = Array.isArray(initialRunResult?.family_scopes)
          ? initialRunResult.family_scopes[index]
          : undefined
        return {
          family: {
            key: String(familyScope?.key || `family-${index + 1}`),
            name: String(familyScope?.name || `质控族 ${index + 1}`),
            ruleIds: normalizeLuxianRuleIds(
              Array.isArray(familyScope?.rule_ids)
                ? familyScope.rule_ids.map((item) => String(item))
                : [],
            ),
          },
          jobId: String(jobId),
          status: 'queued' as SichuanBatchJobStatus,
        }
      })
    }
    luxianAggregateOpen.value = true
    void refreshLuxianAggregateJobs(parentJobId, generation)
    startLuxianAggregatePolling(generation)
  }

  async function refreshLuxianAggregateJobs(
    parentJobId?: string,
    expectedGeneration?: number,
    options?: { manual?: boolean },
  ) {
    const generation = expectedGeneration ?? luxianAggregateGeneration
    const isManualRefresh = Boolean(options?.manual ?? expectedGeneration === undefined)
    const effectiveParentJobId = parentJobId || luxianAggregateParentJobId.value
    if (
      pageDisposed ||
      generation !== luxianAggregateGeneration ||
      !luxianAggregateOpen.value ||
      luxianAggregateRefreshInFlightGeneration === generation ||
      (!luxianAggregateJobs.value.length && !effectiveParentJobId)
    ) {
      return
    }
    if (isManualRefresh) {
      luxianAggregateChildReadFailures.clear()
      luxianAggregateChildReadStopped.clear()
    }
    luxianAggregateRefreshInFlightGeneration = generation
    luxianAggregateLoading.value = true
    try {
      let nextJobs: LuxianAggregateJob[] = luxianAggregateJobs.value
      let parentStillRunning = false
      let needsChildFallbackFetch = !effectiveParentJobId

      if (effectiveParentJobId) {
        const parentResult = await getSichuanWorkspaceBatchJob(effectiveParentJobId)
        if (
          pageDisposed ||
          generation !== luxianAggregateGeneration ||
          !luxianAggregateOpen.value
        ) {
          return
        }
        if (!parentResult.success || !parentResult.data) {
          applyTerminalBatchJobStatus(effectiveParentJobId, parentResult.jobStatus)
          luxianAggregatePollReadFailures += 1
          const decision = decidePollReadFailure(
            parentResult.status,
            luxianAggregatePollReadFailures,
            parentResult.jobStatus,
          )
          if (decision !== 'retry') {
            const messageText = String(parentResult.message || '获取总任务状态失败').trim()
            luxianAggregateErrorMessage.value = pollReadFailureMessage(decision, messageText)
            handleBatchJobReadFailure(
              effectiveParentJobId,
              parentResult,
              luxianAggregatePollReadFailures,
            )
            stopLuxianAggregatePolling()
          }
          return
        }
        luxianAggregatePollReadFailures = 0
        luxianAggregateErrorMessage.value = ''
        updateCurrentQcTask(parentResult.data)
        parentStillRunning = isBatchJobRunning(parentResult.data)
        const hasParentChildSummaries =
          (Array.isArray(parentResult.data.child_jobs) && parentResult.data.child_jobs.length > 0) ||
          (Array.isArray(parentResult.data.children) && parentResult.data.children.length > 0)
        nextJobs = buildLuxianAggregateJobsFromParentJob(
          parentResult.data,
          luxianAggregateJobs.value,
        )
        // 列表轮询阶段仅查父任务；仅当父任务已结束且未附带子摘要时（例如终态 canonical 裁剪）补查一次未终态子项。
        needsChildFallbackFetch = !hasParentChildSummaries && !parentStillRunning
      }

      if (needsChildFallbackFetch) {
        nextJobs = await Promise.all(
          nextJobs.map(async (item) => {
            if (!item.jobId) return item
            if (!isManualRefresh && luxianAggregateChildReadStopped.has(item.jobId)) {
              return item
            }
            const cachedDetail = luxianChildFullDetailCache.get(item.jobId)
            if (cachedDetail) {
              luxianAggregateChildReadFailures.delete(item.jobId)
              luxianAggregateChildReadStopped.delete(item.jobId)
              return {
                ...item,
                status: cachedDetail.status,
                detail: cachedDetail,
                errorMessage: extractChildJobErrorMessage(cachedDetail),
              }
            }
            const result = await getSichuanWorkspaceBatchJob(item.jobId)
            if (!result.success || !result.data) {
              const failures = (luxianAggregateChildReadFailures.get(item.jobId) || 0) + 1
              luxianAggregateChildReadFailures.set(item.jobId, failures)
              const decision = decidePollReadFailure(result.status, failures, result.jobStatus)
              const detailReason = String(result.message || '').trim()
              if (decision !== 'retry') {
                luxianAggregateChildReadStopped.add(item.jobId)
                return {
                  ...item,
                  errorMessage: detailReason ? `详情无法读取：${detailReason}` : '详情无法读取',
                }
              }
              return {
                ...item,
                errorMessage: detailReason || '获取子任务状态失败',
              }
            }
            luxianAggregateChildReadFailures.delete(item.jobId)
            luxianAggregateChildReadStopped.delete(item.jobId)
            if (isCacheableLuxianChildDetail(result.data)) {
              luxianChildFullDetailCache.set(item.jobId, result.data)
            }
            return {
              ...item,
              status: result.data.status,
              detail: result.data,
              errorMessage: extractChildJobErrorMessage(result.data),
            }
          }),
        )
        if (
          pageDisposed ||
          generation !== luxianAggregateGeneration ||
          !luxianAggregateOpen.value
        ) {
          return
        }
      }

      luxianAggregateJobs.value = nextJobs
      if (
        !parentStillRunning &&
        nextJobs.every(
          (item) =>
            !isBatchJobRunning(item.detail || item.status) ||
            luxianAggregateChildReadStopped.has(item.jobId),
        )
      ) {
        stopLuxianAggregatePolling()
        await loadPools()
        if (pageDisposed) return
        await loadRecords()
      }
    } finally {
      if (luxianAggregateRefreshInFlightGeneration === generation) {
        luxianAggregateRefreshInFlightGeneration = null
      }
      if (!pageDisposed && generation === luxianAggregateGeneration) {
        luxianAggregateLoading.value = false
      }
    }
  }

  function startLuxianAggregatePolling(generation = luxianAggregateGeneration) {
    stopLuxianAggregatePolling()
    if (pageDisposed || !luxianAggregateOpen.value) return
    const timer = setInterval(() => {
      if (
        pageDisposed ||
        generation !== luxianAggregateGeneration ||
        timer !== luxianAggregatePollTimer ||
        !luxianAggregateOpen.value
      ) {
        clearInterval(timer)
        if (timer === luxianAggregatePollTimer) stopLuxianAggregatePolling()
        return
      }
      if (luxianAggregateRefreshInFlightGeneration === generation) return
      void refreshLuxianAggregateJobs(undefined, generation)
    }, 3000)
    luxianAggregatePollTimer = timer
  }

  function stopLuxianAggregatePolling() {
    if (luxianAggregatePollTimer) {
      clearInterval(luxianAggregatePollTimer)
      luxianAggregatePollTimer = null
    }
    luxianAggregatePollReadFailures = 0
  }

  function closeLuxianAggregateDrawer() {
    luxianAggregateGeneration += 1
    stopLuxianAggregatePolling()
    luxianAggregateLoading.value = false
    luxianAggregateOpen.value = false
    luxianAggregateParentJobId.value = ''
    luxianAggregateErrorMessage.value = ''
    luxianAggregateChildReadFailures.clear()
    luxianAggregateChildReadStopped.clear()
    if (!pageDisposed && currentQcTask.value && isBatchJobRunning(currentQcTask.value)) {
      startCurrentQcTaskPolling(currentQcTask.value.id)
    }
  }

  async function openLuxianAggregateChildJob(item: LuxianAggregateJob) {
    const jobId = String(item.jobId || '').trim()
    if (!jobId) return
    luxianAggregateGeneration += 1
    luxianAggregateOpen.value = false
    stopLuxianAggregatePolling()
    await openBatchJob(jobId)
  }

  function luxianAggregateDisplayCounts(item: LuxianAggregateJob): Record<string, number> {
    return item.detail ? buildBatchJobPresentation(item.detail).statusCounts : {}
  }

  function luxianAggregateStatusChips(item: LuxianAggregateJob) {
    return item.detail ? buildBatchJobPresentation(item.detail).statusChips : []
  }

  function luxianAggregateAttentionCount(item: LuxianAggregateJob): number {
    const counts = luxianAggregateDisplayCounts(item)
    return (
      Number(counts.non_compliant || 0) +
      Number(counts.ai_suggested_non_compliant || 0) +
      Number(counts.uncertain || 0) +
      Number(counts.technical_error || 0)
    )
  }

  function luxianAggregateItemPriority(item: LuxianAggregateJob): number {
    if (['failed', 'canceled'].includes(item.status)) return 6
    const counts = luxianAggregateDisplayCounts(item)
    if (Number(counts.technical_error || 0) > 0 || Number(counts.non_compliant || 0) > 0) {
      return 5
    }
    if (
      Number(counts.ai_suggested_non_compliant || 0) > 0 ||
      Number(counts.uncertain || 0) > 0 ||
      Number(counts.data_gap || 0) > 0
    ) {
      return 4
    }
    if (isBatchJobRunning(item.detail || item.status)) return 3
    if (Number(counts.compliant || 0) > 0 || Number(counts.ai_suggested_compliant || 0) > 0) {
      return 2
    }
    return 1
  }

  function luxianAggregateItemPriorityClass(item: LuxianAggregateJob): string {
    const priority = luxianAggregateItemPriority(item)
    if (priority >= 5) return 'is-danger'
    if (priority === 4) return 'is-warning'
    if (priority === 3) return 'is-running'
    return 'is-calm'
  }

  function luxianAggregateActionText(item: LuxianAggregateJob): string {
    if (['failed', 'canceled'].includes(item.status)) return '查看异常'
    const attentionCount = luxianAggregateAttentionCount(item)
    if (attentionCount > 0) return `查看 ${attentionCount} 项关注结果`
    const counts = luxianAggregateDisplayCounts(item)
    if (Number(counts.data_gap || 0) > 0) return '查看缺失原因'
    return '查看详情'
  }

  function luxianAggregateResultSummary(item: LuxianAggregateJob): string {
    if (item.detail) return buildBatchJobPresentation(item.detail).overviewText
    if (item.status === 'queued') return '任务已创建，等待后台执行。'
    if (item.status === 'running') return '任务执行中，等待结果回写。'
    return item.errorMessage || '暂无结果摘要。'
  }

  async function loadLatestSyncJob() {
    const requestSequence = ++syncRequestSequence
    const poolId = selectedPoolId.value
    if (!poolId) {
      syncJobGeneration += 1
      syncJobDetail.value = undefined
      stopSyncJobPolling()
      return
    }
    const result = await getLatestManualSamplePoolSyncJob(poolId)
    if (pageDisposed || requestSequence !== syncRequestSequence || poolId !== selectedPoolId.value) return
    if (!result.success) return
    const generation = ++syncJobGeneration
    syncJobDetail.value = result.data || undefined
    if (syncJobDetail.value && isSyncJobRunning(syncJobDetail.value.status)) {
      startSyncJobPolling(syncJobDetail.value.id, generation)
    } else {
      stopSyncJobPolling()
    }
  }

  async function openSyncJob(jobId: string) {
    const generation = ++syncJobGeneration
    stopSyncJobPolling()
    const result = await getManualSamplePoolSyncJob(jobId)
    if (pageDisposed || generation !== syncJobGeneration) return
    if (!result.success || !result.data) {
      message.error(result.message || '获取样本同步任务失败')
      return
    }
    syncJobDetail.value = result.data
    if (isSyncJobRunning(result.data.status)) {
      startSyncJobPolling(jobId, generation)
    } else {
      updateImportWorkflowFromSyncJob(result.data)
      await loadPools()
      if (pageDisposed) return
      await loadRecords()
    }
  }

  function canOpenSingleRecordComparisonForJob(job: SichuanBatchJob): boolean {
    const normalizedStatus = String(job.status || '')
      .trim()
      .toLowerCase()
    if (normalizedStatus !== 'completed' || isBatchJobRunning(job)) {
      return false
    }
    if (String(job.summary?.execution_status || '').trim().toLowerCase() === 'failed') {
      return false
    }
    if (String(job.job_kind || '').trim().toLowerCase() === 'parent') {
      return false
    }
    const filters = job.filters && typeof job.filters === 'object' ? job.filters : {}
    const jobRuleSetKey = String(
      job.rule_set_key ||
        (job as unknown as Record<string, unknown>).rule_set_id ||
        job.summary?.rule_set_key ||
        filters.rule_set_key ||
        filters.rule_set_id ||
        '',
    )
      .trim()
      .toLowerCase()
    return (
      jobRuleSetKey === LUXIAN_0609_RULE_SET_KEY || jobRuleSetKey.startsWith('luxian_0609')
    )
  }

  async function openCurrentTaskResult(jobId: string) {
    const response = await getSichuanWorkspaceBatchJob(jobId)
    if (pageDisposed) return
    if (!response.success || !response.data) {
      message.error(response.message || '获取任务详情失败')
      return
    }
    const job = response.data
    updateCurrentQcTask(job)
    const refs = job.filters?.record_refs
    // 只用任务冻结的完整身份，不用当前勾选项或仅凭住院号匹配；
    // 仅对已成功完成的 0609 单病历任务打开对照页，其余状态或规则集统一打开任务抽屉。
    if (canOpenSingleRecordComparisonForJob(job) && Array.isArray(refs) && refs.length === 1) {
      const ref = refs[0] as Record<string, unknown> | null
      const instituteId = String(ref?.institute_id || '').trim()
      const patientId = String(ref?.patient_id || '').trim()
      const visitId = String(ref?.visit_id || '').trim()
      if (instituteId && patientId && visitId) {
        const record = records.value.find(
          (item) =>
            item.matched_institute_id === instituteId &&
            item.matched_patient_id === patientId &&
            item.matched_visit_id === visitId,
        )
        openRecordResultComparison(
          record
            ? resolveRecordResultFocus(record)
            : {
                instituteId,
                patientId,
                visitId,
                recordId: visitId,
                patientName: '',
                admissionTime: '',
                dischargeTime: '',
                label: `住院号 ${visitId}`,
              },
          record,
        )
        return
      }
    }
    await openBatchJob(jobId)
  }

  async function openBatchJob(jobId: string, options?: { forceRefresh?: boolean }) {
    const normalizedJobId = String(jobId || '').trim()
    if (!normalizedJobId) return
    const generation = ++batchJobGeneration
    stopBatchJobPolling()
    batchJobDebugRequestId += 1
    batchJobDebugLoading.value = false
    if (currentQcTask.value?.id === normalizedJobId) {
      stopCurrentQcTaskPolling()
    }
    const cachedDetail = !options?.forceRefresh
      ? luxianChildFullDetailCache.get(normalizedJobId)
      : undefined
    batchJobDebugSnapshot.value = null
    batchResultOpen.value = true
    if (cachedDetail) {
      batchJobLoading.value = false
      updateCurrentQcTask(cachedDetail)
      batchJobDetail.value = cachedDetail
      void fetchBatchJobDebugSnapshot(normalizedJobId)
      return
    }
    batchJobLoading.value = true
    const result = await getSichuanWorkspaceBatchJob(normalizedJobId)
    if (pageDisposed || generation !== batchJobGeneration || !batchResultOpen.value) return
    batchJobLoading.value = false
    if (!result.success || !result.data) {
      message.error(result.message || '获取任务详情失败')
      return
    }
    updateCurrentQcTask(result.data)
    if (String(result.data.job_kind || '').toLowerCase() === 'parent') {
      batchResultOpen.value = false
      batchJobDetail.value = null
      await openLuxianAggregateParentJob(normalizedJobId)
      return
    }
    if (isCacheableLuxianChildDetail(result.data)) {
      luxianChildFullDetailCache.set(normalizedJobId, result.data)
    }
    batchJobDetail.value = result.data
    void fetchBatchJobDebugSnapshot(normalizedJobId)
    if (isBatchJobRunning(result.data)) {
      startBatchJobPolling(normalizedJobId, generation)
    }
  }

  async function fetchBatchJobDebugSnapshot(
    jobId: string,
    options?: { ruleJobId?: string; itemLimit?: number },
  ) {
    const normalizedJobId = String(jobId || '').trim()
    if (!normalizedJobId || pageDisposed) return null
    const requestId = ++batchJobDebugRequestId
    batchJobDebugLoading.value = true
    try {
      const result = await getSichuanWorkspaceBatchJobDebugSnapshot(normalizedJobId, {
        rule_job_id: options?.ruleJobId,
        item_limit: options?.itemLimit,
      })
      if (pageDisposed || requestId !== batchJobDebugRequestId || !batchResultOpen.value) {
        return null
      }
      if (!result.success || !result.data) {
        message.warning(result.message || '调试信息暂不可用，质控结果仍可正常查看')
        return null
      }
      batchJobDebugSnapshot.value = result.data
      return result.data
    } catch (error: any) {
      if (!pageDisposed && requestId === batchJobDebugRequestId && batchResultOpen.value) {
        message.warning(error?.message || '调试信息暂不可用，质控结果仍可正常查看')
      }
      return null
    } finally {
      if (!pageDisposed && requestId === batchJobDebugRequestId) {
        batchJobDebugLoading.value = false
      }
    }
  }

  function closeBatchDrawer() {
    batchJobGeneration += 1
    stopBatchJobPolling()
    batchJobDebugRequestId += 1
    batchJobLoading.value = false
    batchResultOpen.value = false
    batchJobDetail.value = null
    batchJobDebugSnapshot.value = null
    batchJobDebugLoading.value = false
    if (!pageDisposed && currentQcTask.value && isBatchJobRunning(currentQcTask.value)) {
      startCurrentQcTaskPolling(currentQcTask.value.id)
    }
  }

  function isBatchJobRunning(job?: SichuanBatchJob | string) {
    return isBatchJobPollingActive(typeof job === 'string' ? { status: job } : job)
  }

  function stopBatchJobPolling() {
    if (batchJobPollTimer) {
      clearInterval(batchJobPollTimer)
      batchJobPollTimer = null
    }
    batchJobPollTick = 0
    batchJobPollReadFailures = 0
  }

  function startCurrentQcTaskPolling(jobId: string, generation = currentQcTaskGeneration) {
    const normalizedJobId = String(jobId || '').trim()
    if (pageDisposed || !normalizedJobId || currentQcTaskPollTimer) return
    currentQcTaskPollReadFailures = 0
    let tickInFlight = false
    const timer = setInterval(async () => {
      if (
        pageDisposed ||
        generation !== currentQcTaskGeneration ||
        timer !== currentQcTaskPollTimer
      ) {
        clearInterval(timer)
        return
      }
      if (batchResultOpen.value || luxianAggregateOpen.value) {
        stopCurrentQcTaskPolling()
        return
      }
      if (tickInFlight) return
      tickInFlight = true
      try {
        const result = await getSichuanWorkspaceBatchJob(normalizedJobId)
        if (
          pageDisposed ||
          generation !== currentQcTaskGeneration ||
          timer !== currentQcTaskPollTimer ||
          batchResultOpen.value ||
          luxianAggregateOpen.value
        ) {
          return
        }
        if (!result.success || !result.data) {
          applyTerminalBatchJobStatus(normalizedJobId, result.jobStatus)
          currentQcTaskPollReadFailures += 1
          if (handleBatchJobReadFailure(normalizedJobId, result, currentQcTaskPollReadFailures)) {
            stopCurrentQcTaskPolling()
          }
          return
        }
        currentQcTaskPollReadFailures = 0
        currentQcTask.value = result.data
        if (!isBatchJobRunning(result.data)) {
          stopCurrentQcTaskPolling()
          await Promise.all([loadPools({ refreshSyncJob: false, loadRecords: false }), loadRecords()])
        }
      } finally {
        tickInFlight = false
      }
    }, 5000)
    currentQcTaskPollTimer = timer
  }

  function stopCurrentQcTaskPolling() {
    if (currentQcTaskPollTimer) {
      clearInterval(currentQcTaskPollTimer)
      currentQcTaskPollTimer = null
    }
    currentQcTaskPollReadFailures = 0
  }

  function isSyncJobRunning(status?: string) {
    const normalized = String(status || '').toLowerCase()
    return normalized === 'queued' || normalized === 'running'
  }

  function stopSyncJobPolling() {
    if (syncJobPollTimer) {
      clearInterval(syncJobPollTimer)
      syncJobPollTimer = null
    }
  }

  function hasSyncJobReachedPrimaryVisible(job: ManualSamplePoolSyncJob): boolean {
    const progress = job.summary?.progress || {}
    const phase = String(progress.phase || '') as SyncPhase | ''
    return (
      progress.primary_visible === true ||
      ['primary_visible', 'detail_sync', 'bundle_refresh'].includes(phase)
    )
  }

  function startSyncJobPolling(jobId: string, generation = syncJobGeneration) {
    stopSyncJobPolling()
    if (pageDisposed || !String(jobId || '').trim()) return
    let tickInFlight = false
    let consecutiveFailures = 0
    const timer = setInterval(async () => {
      if (pageDisposed || generation !== syncJobGeneration || timer !== syncJobPollTimer) {
        clearInterval(timer)
        return
      }
      if (tickInFlight) return
      tickInFlight = true
      try {
        const result = await getManualSamplePoolSyncJob(jobId)
        if (pageDisposed || generation !== syncJobGeneration || timer !== syncJobPollTimer) {
          return
        }
        if (!result.success || !result.data) {
          consecutiveFailures += 1
          if (consecutiveFailures >= MAX_SYNC_JOB_POLL_FAILURES) {
            stopSyncJobPolling()
            message.warning(
              result.message || '同步任务状态连续获取失败，已暂停自动刷新，请稍后手动刷新',
            )
          }
          return
        }
        consecutiveFailures = 0
        syncJobDetail.value = result.data
        if (
          isSyncJobRunning(result.data.status) &&
          hasSyncJobReachedPrimaryVisible(result.data) &&
          !primaryVisibleRefreshedSyncJobs.has(jobId)
        ) {
          primaryVisibleRefreshedSyncJobs.add(jobId)
          await Promise.all([loadPools({ refreshSyncJob: false, loadRecords: false }), loadRecords()])
          if (pageDisposed || generation !== syncJobGeneration || timer !== syncJobPollTimer) {
            return
          }
        }
        if (!isSyncJobRunning(result.data.status)) {
          stopSyncJobPolling()
          updateImportWorkflowFromSyncJob(result.data)
          const failed = String(result.data.status || '').toLowerCase() === 'failed'
          await loadPools({ refreshSyncJob: false, loadRecords: !failed })
        }
      } catch (error: any) {
        if (pageDisposed || generation !== syncJobGeneration || timer !== syncJobPollTimer) {
          return
        }
        consecutiveFailures += 1
        if (consecutiveFailures >= MAX_SYNC_JOB_POLL_FAILURES) {
          stopSyncJobPolling()
          message.warning(
            error?.message || '同步任务状态连续获取失败，已暂停自动刷新，请稍后手动刷新',
          )
        }
      } finally {
        tickInFlight = false
      }
    }, 3000)
    syncJobPollTimer = timer
  }

  function updateImportWorkflowFromSyncJob(job: ManualSamplePoolSyncJob) {
    if (!importWorkflow.value || importWorkflow.value.poolId !== job.pool_id) return
    const status = String(job.status || '').toLowerCase()
    if (status === 'failed') {
      importWorkflow.value = {
        ...importWorkflow.value,
        status: 'sync_failed',
        message: customerFacingSyncError(job.error_message),
      }
      return
    }
    if (status !== 'completed') return
    const progress = syncRecordProgress.value
    importWorkflow.value = {
      ...importWorkflow.value,
      status: 'synced',
      message: `已同步 ${progress.completed}/${progress.total} 份病历，文书就绪 ${progress.ready} 份。`,
    }
  }

  function startBatchJobPolling(jobId: string, generation = batchJobGeneration) {
    stopBatchJobPolling()
    if (pageDisposed || !batchResultOpen.value) return
    let tickInFlight = false
    const timer = setInterval(async () => {
      if (
        pageDisposed ||
        generation !== batchJobGeneration ||
        timer !== batchJobPollTimer ||
        !batchResultOpen.value
      ) {
        clearInterval(timer)
        if (timer === batchJobPollTimer) stopBatchJobPolling()
        return
      }
      if (tickInFlight) return
      tickInFlight = true
      try {
        batchJobPollTick += 1
        const result = await getSichuanWorkspaceBatchJob(jobId)
        if (
          pageDisposed ||
          generation !== batchJobGeneration ||
          timer !== batchJobPollTimer ||
          !batchResultOpen.value
        ) {
          return
        }
        if (!result.success || !result.data) {
          applyTerminalBatchJobStatus(jobId, result.jobStatus)
          batchJobPollReadFailures += 1
          if (handleBatchJobReadFailure(jobId, result, batchJobPollReadFailures)) {
            stopBatchJobPolling()
          }
          return
        }
        batchJobPollReadFailures = 0
        batchJobDetail.value = result.data
        updateCurrentQcTask(result.data)
        if (batchJobPollTick % 3 === 0 || !isBatchJobRunning(result.data)) {
          void fetchBatchJobDebugSnapshot(jobId)
        }
        if (!isBatchJobRunning(result.data)) {
          if (isCacheableLuxianChildDetail(result.data)) {
            luxianChildFullDetailCache.set(jobId, result.data)
          }
          stopBatchJobPolling()
          await loadPools()
          if (pageDisposed) return
          await loadRecords()
        }
      } finally {
        tickInFlight = false
      }
    }, 3000)
    batchJobPollTimer = timer
  }

  async function handleCancelBatchJob(jobId: string) {
    const normalizedJobId = String(jobId || '').trim()
    if (!normalizedJobId) return
    cancelBatchJobLoading.value = true
    try {
      const result = await cancelSichuanWorkspaceBatchJob(normalizedJobId)
      if (pageDisposed) return
      if (!result.success || !result.data) {
        message.error(result.message || '停止质控任务失败')
        return
      }
      luxianChildFullDetailCache.delete(normalizedJobId)
      stopBatchJobPolling()
      stopCurrentQcTaskPolling()
      if (currentQcTask.value?.id === normalizedJobId) {
        currentQcTaskGeneration += 1
      }
      if (
        batchResultOpen.value &&
        (!batchJobDetail.value || batchJobDetail.value.id === normalizedJobId)
      ) {
        batchJobDetail.value = result.data
      }
      updateCurrentQcTask(result.data)
      clearLastRunSubmissionForCanceledJob(normalizedJobId)
      message.success('已停止本次质控任务，已返回结果仍可查看')
      await loadPools()
      if (pageDisposed) return
      await loadRecords()
    } finally {
      if (!pageDisposed) {
        cancelBatchJobLoading.value = false
      }
    }
  }

  function clearLastRunSubmissionForCanceledJob(jobId: string) {
    const submission = lastRunSubmission.value
    if (!submission) return
    const submittedJobIds = [submission.jobId, ...(submission.jobIds || [])]
      .map((item) => String(item || '').trim())
      .filter(Boolean)
    if (!submittedJobIds.includes(jobId)) return
    message.destroy(submission.key)
    lastRunSubmission.value = undefined
  }

  function confirmCancelBatchJob(jobId: string) {
    const normalizedJobId = String(jobId || '').trim()
    if (!normalizedJobId || cancelBatchJobLoading.value) return
    workstationConfirmation.confirm({
      title: '停止当前质控任务？',
      content: '停止后将保留已返回结果，后续未执行的病历和质控点不再继续。',
      okText: '停止质控',
      cancelText: '继续等待',
      okButtonProps: { danger: true },
      async onOk() {
        await handleCancelBatchJob(normalizedJobId)
      },
    })
  }

  async function downloadBatchReport(jobId: string, format: 'xlsx' | 'csv' | 'html') {
    if (!jobId) {
      message.warning('当前任务详情未加载完成，暂时无法导出报告')
      return
    }
    const result = await exportSichuanWorkspaceBatchJob({ job_id: jobId, format })
    if (!result.success || !result.data) {
      message.error(result.message || '导出验证任务失败')
      return
    }
    let blob: Blob
    try {
      blob = await normalizeBatchExportBlob(result.data, format)
    } catch (error: any) {
      message.error(error?.message || '导出验证任务失败')
      return
    }
    downloadBlob(blob, `manual-sample-validation-${jobId}.${format}`)
    message.success(format === 'html' ? 'HTML 质控明细已开始下载' : '质控报告已开始下载')
  }

  async function handleExportBatchReport(format: 'xlsx' | 'csv' | 'html' = 'html') {
    const jobId = String(batchJobDetail.value?.id || '').trim()
    await downloadBatchReport(jobId, format)
  }

  async function handleExportTaskHistoryJob(job: SichuanBatchJob) {
    const jobId = String(job?.id || '').trim()
    await downloadBatchReport(jobId, 'html')
  }

  async function reviewBatchJob(jobId: string): Promise<SichuanBatchJob | null> {
    const normalizedJobId = String(jobId || '').trim()
    if (!normalizedJobId) {
      message.warning('当前任务未加载完成，暂时无法复核')
      return null
    }
    reviewBatchJobLoadingId.value = normalizedJobId
    try {
      const result = await reviewSichuanWorkspaceBatchJob(normalizedJobId)
      if (!result.success || !result.data?.job) {
        message.error(result.message || '复核本次结果失败')
        return null
      }
      const updatedJob = result.data.job
      luxianChildFullDetailCache.delete(normalizedJobId)
      if (isCacheableLuxianChildDetail(updatedJob)) {
        luxianChildFullDetailCache.set(updatedJob.id, updatedJob)
      } else {
        luxianChildFullDetailCache.delete(updatedJob.id)
      }
      if (luxianAggregateJobs.value.some((item) => item.jobId === updatedJob.id)) {
        luxianAggregateJobs.value = luxianAggregateJobs.value.map((item) =>
          item.jobId === updatedJob.id
            ? {
                ...item,
                status: updatedJob.status,
                detail: updatedJob,
                errorMessage: extractChildJobErrorMessage(updatedJob),
              }
            : item,
        )
      }
      updateCurrentQcTask(updatedJob)
      if (batchJobDetail.value?.id === updatedJob.id) {
        batchJobDetail.value = updatedJob
      }
      const findingCount = Number(result.data.review_report?.summary?.total_findings || 0)
      message.success(
        findingCount > 0 ? `复核完成，发现 ${findingCount} 条复核建议` : '复核完成，暂无高风险建议',
      )
      return updatedJob
    } finally {
      reviewBatchJobLoadingId.value = ''
    }
  }

  async function handleReviewTaskHistoryJob(job: SichuanBatchJob) {
    await reviewBatchJob(job.id)
  }

  async function handleReviewBatchResult() {
    await reviewBatchJob(String(batchJobDetail.value?.id || ''))
  }

  onMounted(() => {
    window.addEventListener('resize', updateCustomerSampleTourCardPosition)
    window.addEventListener('scroll', updateCustomerSampleTourCardPosition, true)
    const defaults = loadExecutionConcurrencyDefault()
    const directory = loadRuleSets()
    const catalog = loadLuxian0609RuleCatalog()
    void Promise.allSettled([defaults, directory, catalog]).then((results) => {
      if (pageDisposed) return
      initialConfigFailed.value = results.some((result) => result.status === 'rejected')
      initialConfigLoading.value = false
      if (initialConfigFailed.value) message.error('配置加载失败，请刷新页面后再启动质控')
    })
    // 规则集目录决定筛选口径，必须先完成；并发参数和完整规则说明不阻挡列表。
    void directory.then(async () => {
      if (pageDisposed) return
      await loadPools()
      if (pageDisposed) return
      await restoreCurrentQcTaskForSelectedPool()
      if (!pageDisposed) openInitialCustomerSampleGuide()
    }).catch(() => {
      if (!pageDisposed) message.error('加载样本列表失败，请刷新重试')
    })
  })

  function disposePage() {
    if (pageDisposed) return
    pageDisposed = true
    currentQcTaskGeneration += 1
    batchJobGeneration += 1
    syncJobGeneration += 1
    luxianAggregateGeneration += 1
    batchJobDebugRequestId += 1
    copyDiffBaselineGeneration += 1
    window.removeEventListener('resize', updateCustomerSampleTourCardPosition)
    window.removeEventListener('scroll', updateCustomerSampleTourCardPosition, true)
    stopCustomerSampleGuidePositionTimer()
    stopBatchJobPolling()
    stopCurrentQcTaskPolling()
    stopLuxianAggregatePolling()
    stopSyncJobPolling()
    stopSyncStatusAutoHideTimer()
    luxianChildFullDetailCache.clear()
    luxianAggregateChildReadFailures.clear()
    luxianAggregateChildReadStopped.clear()
  }

  onBeforeUnmount(disposePage)
  onUnmounted(disposePage)

  return {
    initialConfigLoading,
    activeCopyDiffContext,
    activeRecord,
    addEditableCopyDocument,
    addEditableCopyOrderDocument,
    allLuxianRuleIds,
    backlogBucketCardClass,
    backlogBucketTagClass,
    batchJobDetail,
    batchJobDebugLoading,
    batchJobDebugSnapshot,
    batchJobLoading,
    batchResultOpen,
    bundleStatusHint,
    bundleStatusLabel,
    cancelBatchJobLoading,
    clearLuxianRuleScope,
    clearSelectedRecords,
    closeBatchDrawer,
    closeCustomerSampleGuide,
    closeEditableCopyDrawer,
    closeLuxianAggregateDrawer,
    closeRecordResultComparison,
    Compass,
    confirmCancelBatchJob,
    confirmDeletePool,
    coverageLabel,
    coverageOptions,
    currentCustomerSampleGuideStep,
    currentQcTask,
    currentQcTaskLoading,
    currentScopeDescription,
    CUSTOMER_TEST_POOL_ID,
    customerSampleGuideOpen,
    customerSampleGuideStepIndex,
    customerSampleGuideSteps,
    customerSampleGuideTargetClass,
    CustomerSampleQcTaskStatusBar,
    customerSampleTourCardStyle,
    deletingPoolIds,
    detailOpen,
    dismissSyncStatusBar,
    editableCopyActiveDocument,
    editableCopyDiffSummary,
    editableCopyDocumentFilter,
    editableCopyDocumentGroups,
    editableCopyDocumentQuery,
    editableCopyDraft,
    editableCopyEnabledDocumentCount,
    editableCopyFilteredDocuments,
    editableCopyIsDeepCloneMode,
    editableCopyLoading,
    editableCopyNewDocumentType,
    editableCopyOpen,
    editableCopyOrderTypeFilter,
    editableCopyOrderFilters,
    editableCopyOrderRows,
    editableCopyScopedOrderRows,
    editableCopyReadonly,
    editableCopySaveAndRunLoading,
    editableCopySaving,
    editableCopySavingMessage,
    editableCopySourceRecord,
    editableCopyVisibleOrderRows,
    exactReviewAcceptance,
    exactReviewBacklogBuckets,
    exactReviewError,
    exactReviewLoading,
    exactReviewReasonTags,
    exactReviewStatusCards,
    expandedLuxianRuleFamilyKeys,
    FilePlus2,
    filters,
    formatDateTime,
    formatEditableCopyDocumentMeta,
    formatEditableCopyOrderGroupMeta,
    fetchBatchJobDebugSnapshot,
    getBatchJobStatusTagClass,
    getBatchJobStatusText,
    goToCustomerSampleGuideStep,
    goToNextCustomerSampleGuideStep,
    goToPreviousCustomerSampleGuideStep,
    handleCancelBatchJob,
    handleDownloadTemplate,
    handleExportBatchReport,
    handleExportCurrentTask,
    handleFilterChange,
    handleHospitalizationSync,
    handleImportFileSelect,
    handleImportPool,
    handleInternalDiagnosticChange,
    handleLuxianScopeToggle,
    handleMoreActionKey,
    handlePoolChange,
    handlePoolManagementSearch,
    handleRetrySync,
    handleReviewBatchResult,
    handleReviewCurrentTask,
    handleRuleSetChange,
    handleRunPool,
    handleSearchRecords,
    handleSyncPoolRecords,
    History,
    hospitalizationPreviewMetrics,
    hospitalizationScopeNeedsDischargeRange,
    hospitalizationScopeOptions,
    hospitalizationSyncCanSubmit,
    hospitalizationSyncDepartmentOptions,
    hospitalizationSyncForm,
    hospitalizationSyncModalOpen,
    hospitalizationSyncOkText,
    hospitalizationSyncPreview,
    hospitalizationSyncPreviewError,
    hospitalizationSyncPreviewLoading,
    hospitalizationSyncSubmitting,
    importFileList,
    importForm,
    importingPool,
    importModalOpen,
    importWorkflow,
    importWorkflowSteps,
    InboxOutlined,
    internalDiagnosticExpanded,
    internalDiagnosticKeys,
    isAllLuxianRulesSelected,
    isEditableCopyDocumentGroupExpanded,
    isEditableCopyDocumentModified,
    isEditableOrderDocument,
    isLastCustomerSampleGuideStep,
    isLuxian0609Mode,
    isLuxianScopeExpanded,
    isSyncedOnlyValidationMode,
    itemColumns,
    itemLoading,
    loadManagedPools,
    loadRecords,
    luxianAggregateActionText,
    luxianAggregateErrorMessage,
    luxianAggregateHeadline,
    luxianAggregateItemPriorityClass,
    luxianAggregateLoading,
    luxianAggregateOpen,
    luxianAggregateResultOverview,
    luxianAggregateResultSummary,
    luxianAggregateSortedJobs,
    luxianAggregateStatusChips,
    luxianRuleFamilies,
    LuxianRuleScopePanel,
    luxianScopeHelperText,
    luxianScopeModeText,
    luxianScopeOpen,
    mainRuleSets,
    managedPools,
    matchLoading,
    matchStatusHint,
    matchStatusLabel,
    matchStatusOptions,
    openBatchJob,
    openCurrentTaskResult,
    openCustomerSampleGuide,
    openLuxianAggregateChildJob,
    openPatientDoctorWorkstation,
    openPoolManagement,
    openSyncDetailDrawer,
    openTaskHistoryPage,
    openTestRecordDrawer,
    paginationConfig,
    parallelOptions,
    poolDeletionDisabled,
    poolJobStatusLabel,
    poolLoading,
    poolManagementLoading,
    poolManagementOpen,
    poolManagementPagination,
    poolManagementQuery,
    poolOptions,
    QCRecordResultComparisonDrawer,
    QCReviewDrawer,
    ReadonlyMedicalDocumentContent,
    recordResultComparisonFocus,
    recordResultComparisonOpen,
    records,
    recordsLoadError,
    recordScopeHint,
    refreshHospitalizationScopePreview,
    refreshLuxianAggregateJobs,
    removeEditableCopyDocument,
    resetFilters,
    resetImportForm,
    resolveEditableOrderTypeLabel,
    resolveRecordResultFocus,
    reviewBatchJobLoadingId,
    reviewDrawerRecord,
    reviewDrawerVisible,
    rowSelection,
    ruleSetCardClass,
    ruleSetDirectoryFallbackActive,
    ruleSetScopeLabel,
    runButtonDisabled,
    runButtonText,
    runLoading,
    runOptions,
    runPoolMatch,
    saveEditableCopy,
    scrollToLuxianScope,
    selectEditableCopyDocument,
    selectEditableCopyOrderGroup,
    selectedLuxianCustomerRuleIds,
    selectedLuxianFamilyCount,
    selectedPool,
    selectedPoolId,
    selectedRecordStats,
    selectedRuleSet,
    selectedRuleSetCoverageChips,
    selectedRuleSetRuleCountText,
    selectedRunScopeSummary,
    selectLuxianRuleFamily,
    SemanticRulesBatchResultDrawer,
    Settings2,
    showSyncStatusBar,
    startSyntheticCaseFromGuide,
    summarizeRecordScope,
    summaryCards,
    syncCustomerStepText,
    syncDetailDrawerOpen,
    syncHospitalizationSummary,
    syncJobDetail,
    syncJobStatusColor,
    syncJobStatusText,
    syncLoading,
    syncProgress,
    syncRecordProgress,
    syncResolvedStats,
    syncResultNotice,
    syncStatusBar,
    tableEmptyText,
    testRecordDocumentTypeOptions,
    toggleAllLuxianRuleFamilies,
    toggleEditableCopyDocumentGroup,
    toggleInternalDiagnostic,
    toggleLuxianRule,
    toggleLuxianRuleFamilyExpanded,
    Trash2,
    workflowSteps,
  }
}
