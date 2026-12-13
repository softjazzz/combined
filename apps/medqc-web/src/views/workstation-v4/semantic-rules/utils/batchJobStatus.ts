const CANCELABLE_BATCH_JOB_STATUSES = new Set([
  'queued',
  'pending',
  'processing',
  'running',
  'in_progress',
])

const ACTIVE_AUTO_RETRY_STATUSES = new Set(['queued', 'running'])

type BatchJobPollingState = {
  status?: string | null
  total_records?: number | null
  success_count?: number | null
  failed_count?: number | null
  customer_rule_count?: number | null
  execution_rule_count?: number | null
  has_results?: boolean | null
  progress?: unknown
  filters?: unknown
  failed_records?: unknown
  summary?: unknown
}

export type BatchJobSummaryCounts = {
  totalRecords: number | null
  processedRecords: number | null
  completeRecords: number | null
  partialRecords: number | null
  materialFailedRecords: number | null
  customerRuleCount: number | null
  executionRuleCount: number | null
  expectedExecutableRuleCount: number | null
  executableResultCount: number | null
  completedRuleCount: number | null
  failedRuleCount: number | null
  confirmedIssueCount: number | null
}

export type BatchJobDisplayStatus = {
  label: string
  tone: 'success' | 'warning' | 'danger' | 'info' | 'neutral'
  className: string
}

export function formatBatchCount(value: number): string {
  return Math.trunc(value).toLocaleString('en-US')
}

export function resolveBatchJobSummaryCounts(
  job?: BatchJobPollingState | null,
): BatchJobSummaryCounts {
  const summary = asRecord(job?.summary)
  const progress = asRecord(job?.progress)
  const summaryProgress = asRecord(summary.progress)
  const filters = asRecord(job?.filters)
  const statusCounts = asRecord(
    summary.status_counts ?? summary.status_breakdown ?? summary.display_status_counts,
  )

  const totalRecords =
    finiteNonNegativeInt(summary.total_records) ??
    finiteNonNegativeInt(job?.total_records) ??
    finiteNonNegativeInt(filters.dedup_record_count)
  const completeRecords = finiteNonNegativeInt(summary.complete_record_count)
  const partialRecords = finiteNonNegativeInt(summary.partial_record_count)
  const rawFailedRecords = Array.isArray(job?.failed_records) ? job.failed_records : []
  let classifiedRuleFailures = 0
  let unkeyedMaterialFailures = 0
  const materialFailureCaseKeys = new Set<string>()
  let ambiguousFailures = 0
  for (const entry of rawFailedRecords) {
    const row = asRecord(entry)
    const phase = String(row.error_phase || '')
      .trim()
      .toLowerCase()
    const hasRuleId = Boolean(String(row.rule_id || row.rule_code || '').trim())
    if (phase === 'material_capture' && !hasRuleId) {
      const instituteId = String(row.institute_id || '').trim()
      const patientId = String(row.patient_id || '').trim()
      const visitId = String(row.visit_id || '').trim()
      const caseKey =
        (instituteId && patientId && visitId
          ? `${instituteId}|${patientId}|${visitId}`
          : String(row.record_ref || row.record_key || row.record_id || '').trim()) || ''
      if (caseKey) {
        materialFailureCaseKeys.add(caseKey)
      } else {
        unkeyedMaterialFailures += 1
      }
    } else if (hasRuleId && phase !== 'material_capture') {
      classifiedRuleFailures += 1
    } else {
      ambiguousFailures += 1
    }
  }
  const derivedMaterialFailedRecords =
    rawFailedRecords.length > 0 &&
    ambiguousFailures === 0 &&
    materialFailureCaseKeys.size + unkeyedMaterialFailures > 0
      ? materialFailureCaseKeys.size + unkeyedMaterialFailures
      : null
  const materialFailedRecords =
    finiteNonNegativeInt(summary.material_failed_record_count) ?? derivedMaterialFailedRecords
  const explicitProcessed =
    finiteNonNegativeInt(progress.processed_records) ??
    finiteNonNegativeInt(summaryProgress.processed_records)
  const derivedProcessed =
    completeRecords !== null && partialRecords !== null
      ? completeRecords + partialRecords + (materialFailedRecords ?? 0)
      : null
  const processedRecords =
    explicitProcessed ??
    (derivedProcessed !== null && totalRecords !== null
      ? Math.min(totalRecords, derivedProcessed)
      : derivedProcessed)

  const customerRuleCount =
    finiteNonNegativeInt(summary.customer_rule_count) ??
    finiteNonNegativeInt(job?.customer_rule_count) ??
    finiteNonNegativeInt(filters.customer_rule_count)
  const executionRuleCount =
    finiteNonNegativeInt(summary.execution_rule_count) ??
    finiteNonNegativeInt(job?.execution_rule_count) ??
    finiteNonNegativeInt(filters.execution_rule_count)
  const expectedExecutableRuleCount =
    totalRecords !== null &&
    totalRecords > 0 &&
    executionRuleCount !== null &&
    executionRuleCount > 0
      ? totalRecords * executionRuleCount
      : null

  const executableResultCount = finiteNonNegativeInt(summary.executable_result_count)
  const completedRuleCount = finiteNonNegativeInt(summary.completed_rule_count)
  const failedRuleCount =
    finiteNonNegativeInt(summary.failed_rule_count) ??
    (rawFailedRecords.length > 0 && ambiguousFailures === 0 && classifiedRuleFailures > 0
      ? classifiedRuleFailures
      : null)
  const confirmedIssueCount =
    finiteNonNegativeInt(summary.confirmed_issue_count) ??
    finiteNonNegativeInt(statusCounts.non_compliant)

  return {
    totalRecords,
    processedRecords,
    completeRecords,
    partialRecords,
    materialFailedRecords,
    customerRuleCount,
    executionRuleCount,
    expectedExecutableRuleCount,
    executableResultCount,
    completedRuleCount,
    failedRuleCount,
    confirmedIssueCount,
  }
}

export function resolveBatchJobDisplayStatus(
  job?: BatchJobPollingState | null,
  issuesOnly = false,
): BatchJobDisplayStatus {
  const normalized = String(job?.status || '')
    .trim()
    .toLowerCase()
  if (normalized === 'failed') {
    // 医生只需知道已有结果能否查看，不展示补跑、取材、模型等后台状态。
    if (issuesOnly) {
      if (isBatchJobPollingActive(job)) {
        return { label: '执行中', tone: 'info', className: 'is-running' }
      }
      if (isBatchJobAutoRetryRecovered(job) || isBatchJobPartialCompleted(job)) {
        return { label: '查看已返回结果', tone: 'neutral', className: 'is-muted' }
      }
      return { label: '本次结果暂不可查看', tone: 'neutral', className: 'is-muted' }
    }
    if (isBatchJobPollingActive(job)) {
      return { label: '自动补跑中', tone: 'info', className: 'is-running' }
    }
    if (isBatchJobAutoRetryRecovered(job)) {
      return { label: '已完成（已补跑）', tone: 'success', className: 'is-success' }
    }
    if (isBatchJobPartialCompleted(job)) {
      return { label: '质控部分完成', tone: 'warning', className: 'is-warning' }
    }
    return { label: '执行失败', tone: 'danger', className: 'is-danger' }
  }
  if (normalized === 'completed') {
    return { label: '已完成', tone: 'success', className: 'is-success' }
  }
  if (normalized === 'running') {
    return { label: '执行中', tone: 'info', className: 'is-running' }
  }
  if (normalized === 'queued') {
    return { label: '排队中', tone: 'info', className: 'is-running' }
  }
  if (normalized === 'canceled' || normalized === 'cancelled') {
    return { label: '已取消', tone: 'neutral', className: 'is-muted' }
  }
  return { label: '状态待返回', tone: 'neutral', className: 'is-muted' }
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

function finiteNonNegativeInt(value: unknown): number | null {
  if (value === null || value === undefined || value === '' || typeof value === 'boolean') {
    return null
  }
  const num = Number(value)
  return Number.isFinite(num) && num >= 0 ? Math.trunc(num) : null
}

export function isBatchJobCancelable(status?: string | null): boolean {
  return CANCELABLE_BATCH_JOB_STATUSES.has(
    String(status || '')
      .trim()
      .toLowerCase(),
  )
}

export function isBatchJobPollingActive(job?: BatchJobPollingState | null): boolean {
  if (!job) return false
  if (isBatchJobCancelable(job.status)) return true
  if (
    String(job.status || '')
      .trim()
      .toLowerCase() !== 'failed'
  )
    return false

  const summary = asRecord(job.summary)
  const retry = asRecord(summary.automatic_failed_rule_retry)
  return (
    retry.should_retry === true &&
    ACTIVE_AUTO_RETRY_STATUSES.has(
      String(retry.status || '')
        .trim()
        .toLowerCase(),
    )
  )
}

export function isBatchJobFinished(job?: BatchJobPollingState | null): boolean {
  return (
    ['completed', 'failed', 'canceled', 'cancelled'].includes(
      String(job?.status || '')
        .trim()
        .toLowerCase(),
    ) && !isBatchJobPollingActive(job)
  )
}

export function isBatchJobAutoRetryRecovered(job?: BatchJobPollingState | null): boolean {
  if (
    String(job?.status || '')
      .trim()
      .toLowerCase() !== 'failed'
  )
    return false
  const summary = asRecord(job?.summary)
  const retry = asRecord(summary.automatic_failed_rule_retry)
  const status = String(retry.status || '')
    .trim()
    .toLowerCase()
  const successorStatus = String(retry.successor_status || '')
    .trim()
    .toLowerCase()
  return (
    status === 'completed' &&
    retry.should_retry === false &&
    retry.remaining_failure_count === 0 &&
    successorStatus === 'completed'
  )
}

export function getBatchJobAutoRetryRecoveredRecordCount(
  job?: BatchJobPollingState | null,
): number {
  if (!isBatchJobAutoRetryRecovered(job)) return 0
  const summary = asRecord(job?.summary)
  const retry = asRecord(summary.automatic_failed_rule_retry)
  const count = Number(retry.recovered_record_count ?? 0)
  return Number.isFinite(count) && count > 0 ? Math.trunc(count) : 0
}

/** 只根据后台明确保留的结果判定部分完成，正式返回为零时不使用暂停占位兜底。 */
export function isBatchJobPartialCompleted(job?: BatchJobPollingState | null): boolean {
  if (
    String(job?.status || '')
      .trim()
      .toLowerCase() !== 'failed'
  ) {
    return false
  }
  if (isBatchJobPollingActive(job) || isBatchJobAutoRetryRecovered(job)) {
    return false
  }
  const summary = asRecord(job?.summary)
  const executionStatus = String(summary.execution_status || '')
    .trim()
    .toLowerCase()
  const executableResultCount = finiteNonNegativeInt(summary.executable_result_count)
  if (executionStatus !== 'partial_failed') {
    // 混合取材失败批次可能没有 execution_status，但必须已有可执行结果。
    if (executionStatus) return false
    if (executableResultCount !== null) return executableResultCount > 0
    // 旧概览只有 has_results，无逐病例完成数。
    if (job?.has_results === true) return true
    return (finiteNonNegativeInt(summary.material_failed_record_count) ?? 0) > 0 &&
      (finiteNonNegativeInt(summary.completed_rule_count) ?? 0) > 0
  }
  if (executableResultCount !== null) {
    return executableResultCount > 0
  }
  const savedSignals = [
    finiteNonNegativeInt(summary.complete_record_count),
    finiteNonNegativeInt(summary.partial_record_count),
    finiteNonNegativeInt(summary.completed_rule_count),
    finiteNonNegativeInt(summary.result_count),
    finiteNonNegativeInt(summary.success_count),
    finiteNonNegativeInt(job?.success_count),
  ]
  return job?.has_results === true || savedSignals.some((count) => count !== null && count > 0)
}

/** 基于后端可证实的逐病例完成数、部分完成数和规则失败数生成部分完成提示，不臆造缺失分类。 */
export function getBatchJobPartialCompletionMessage(job?: BatchJobPollingState | null): string {
  if (!isBatchJobPartialCompleted(job)) return ''
  const summary = asRecord(job?.summary)
  const completeRecords = finiteNonNegativeInt(summary.complete_record_count)
  const partialRecords = finiteNonNegativeInt(summary.partial_record_count)
  const executableRules = finiteNonNegativeInt(summary.executable_result_count)
  const returnedRules = executableRules ?? finiteNonNegativeInt(summary.completed_rule_count)
  const failedRules = finiteNonNegativeInt(summary.failed_rule_count)
  const materialFailure = asRecord(summary.material_failure)
  const materialFailedRecords =
    materialFailure.stage === 'material_capture'
      ? finiteNonNegativeInt(summary.material_failed_record_count)
      : null

  const parts: string[] = []
  if (completeRecords !== null || (partialRecords !== null && partialRecords > 0)) {
    if (completeRecords !== null) {
      parts.push(`${completeRecords} 份结果齐全`)
    }
    if (partialRecords !== null && partialRecords > 0) {
      parts.push(`${partialRecords} 份部分完成`)
    }
  } else if (returnedRules !== null && returnedRules > 0) {
    parts.push(`已返回 ${returnedRules} 个规则项`)
  }
  if (materialFailedRecords !== null && materialFailedRecords > 0) {
    parts.push(`${materialFailedRecords} 份病历资料准备失败`)
  }
  if (failedRules !== null && failedRules > 0) {
    parts.push(`${failedRules} 个规则项未完成`)
  }
  return parts.length > 0
    ? `质控部分完成。${parts.join('，')}。可查看已保存结果。`
    : '质控部分完成。可查看已保存结果。'
}

/** 只转述后台自动补跑计划，不从失败原因或规则编号推断重试策略。 */
export function getBatchJobRetryMessage(job?: BatchJobPollingState | null): string {
  if (
    String(job?.status || '')
      .trim()
      .toLowerCase() !== 'failed'
  )
    return ''
  const summary = asRecord(job?.summary)
  const failure = asRecord(summary.material_failure)
  if (failure.stage === 'material_capture' && typeof failure.message === 'string') {
    return failure.message
  }
  if (!summary.automatic_failed_rule_retry) {
    return isBatchJobPartialCompleted(job)
      ? '未返回自动补跑计划，请查看失败原因。'
      : '任务失败；未返回自动补跑计划，请查看失败原因。'
  }
  const retry = asRecord(summary.automatic_failed_rule_retry)
  const status = String(retry.status || '')
    .trim()
    .toLowerCase()
  if (isBatchJobPollingActive(job)) {
    return status === 'queued'
      ? '失败项已排队等待自动补跑，已保存的结果不会被覆盖。'
      : '系统正在自动补跑失败项，已保存的结果不会被覆盖。'
  }
  if (status === 'planned') {
    if (isBatchJobPartialCompleted(job)) return '失败项补跑计划尚未进入执行队列，已保存的结果不会被覆盖。'
    return '失败项补跑计划尚未进入执行队列，任务仍为失败状态；已保存的结果不会被覆盖，请查看失败原因。'
  }
  if (status === 'enqueue_failed') {
    if (isBatchJobPartialCompleted(job)) return '失败项自动补跑未能进入执行队列，请查看失败原因。'
    return '失败项自动补跑未能进入执行队列，任务仍为失败状态；已保存的结果不会被覆盖，请查看失败原因。'
  }
  if (status === 'interrupted') {
    if (isBatchJobPartialCompleted(job)) return '自动补跑已中断，已保存结果保留，请查看失败原因。'
    return '自动补跑已中断，已保存结果保留；任务仍为失败状态，请查看失败原因。'
  }
  if (status === 'exhausted') return '自动补跑次数已用尽，剩余失败项尚未恢复，请查看失败原因。'
  if (status === 'not_retryable') return '后台判定本次失败不适合自动补跑，请查看失败原因。'
  if (isBatchJobAutoRetryRecovered(job)) {
    return '失败项已自动补跑完成，全部病历质控结果均已齐备（原任务保留首次执行快照）。'
  }
  if (status === 'completed') return '自动补跑已结束，任务仍有失败项，请查看失败原因。'
  return '后台未确认自动补跑计划，请查看失败原因。'
}
