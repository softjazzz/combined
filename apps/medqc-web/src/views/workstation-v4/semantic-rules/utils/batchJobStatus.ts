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
  success_count?: number | null
  has_results?: boolean | null
  summary?: unknown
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

/** 仅当任务处于终态 failed、execution_status=partial_failed 且后端证实已有保存结果时为部分完成。 */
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
  if (executionStatus !== 'partial_failed') {
    return false
  }
  const executableResultCount = finiteNonNegativeInt(summary.executable_result_count)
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
    return '任务失败；未返回自动补跑计划，请查看失败原因。'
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
    return '失败项补跑计划尚未进入执行队列，任务仍为失败状态；已保存的结果不会被覆盖，请查看失败原因。'
  }
  if (status === 'enqueue_failed') {
    return '失败项自动补跑未能进入执行队列，任务仍为失败状态；已保存的结果不会被覆盖，请查看失败原因。'
  }
  if (status === 'interrupted') {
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
