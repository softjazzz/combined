import type { SichuanBatchFailedItem, SichuanBatchJob } from '../types'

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
  summary?: unknown
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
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

export function hasRecordLevelBatchFailure(job: SichuanBatchJob) {
  return Boolean(
    job.summary?.material_failure ||
    job.summary?.material_failed_record_count ||
    job.failed_records?.some((failure) => !failure.rule_id || failure.error_phase === 'material_capture'),
  )
}

export function getBatchJobPartialOutcome(job?: SichuanBatchJob | null) {
  if (job?.status !== 'failed' || isBatchJobPollingActive(job) || isBatchJobAutoRetryRecovered(job))
    return null
  // 整份病历取材失败不等于一个质控点失败，不能参与规则项分母计算。
  if (hasRecordLevelBatchFailure(job)) return null
  return describePartialRuleOutcome(
    job.summary?.completed_rule_count ?? job.summary?.result_count,
    job.summary?.failed_rule_count,
  )
}

// 完成数包含已保存的数据缺口和未执行等结果。
export function describePartialRuleOutcome(saved?: number, failed?: number) {
  if (typeof saved !== 'number' || !Number.isSafeInteger(saved) || saved <= 0) return null
  if (typeof failed !== 'number' || !Number.isSafeInteger(failed) || failed <= 0) return null
  return { saved, failed, text: `质控已结束：${saved}/${saved + failed} 项结果已保存，${failed} 项未能判定。` }
}

const failureCategoryLabels: Record<string, string> = {
  execution_contract: '任务冻结合同不满足', execution_timeout: '规则执行超时',
  model_timeout: '模型请求超时', model_connection: '模型连接失败',
  model_rate_limit: '模型服务限流', model_unavailable: '模型服务暂不可用',
  model_request: '模型请求被拒绝', model_configuration: '模型配置不可用',
  model_output: '模型响应不符合合同', privacy_guard: '隐私保护检查未通过',
  model_context: '模型输入超出上下文限制', material: '病历资料准备失败',
}

export function getBatchFailureCategoryLabel(category?: string) {
  return category && Object.prototype.hasOwnProperty.call(failureCategoryLabels, category)
    ? failureCategoryLabels[category]
    : '执行未完成'
}

export function getBatchFailedRuleReason(failure: SichuanBatchFailedItem) {
  if (!failure.error_category && failure.reason_code === 'model_transport_error') return '模型请求失败'
  return getBatchFailureCategoryLabel(failure.error_category)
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
