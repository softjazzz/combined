<template>
  <section
    v-if="showSummary"
    class="batch-task-failure mq-soft"
    :class="summaryCardClass"
    role="status"
    data-testid="batch-task-failure"
  >
    <h3>{{ headingText }}</h3>
    <p v-if="recordSummaryLine" data-testid="batch-task-record-summary">{{ recordSummaryLine }}</p>
    <p v-if="ruleSummaryLine" data-testid="batch-task-rule-summary">{{ ruleSummaryLine }}</p>
    <p v-if="issueSummaryLine" data-testid="batch-task-issue-summary">{{ issueSummaryLine }}</p>
    <p v-if="materialFailure">
      {{ materialFailure.message }} <code>{{ materialFailure.code }}</code>
    </p>
    <p v-else-if="job?.summary?.execution_error">
      {{ errorLabel(job.summary.execution_error.error_category) }}；{{ retryLabel(job.summary.execution_error.retryable) }}
    </p>
    <p v-else-if="!isPartialCompleted && !isAutoRetryActive && !job?.failed_records?.length">
      后台未提供具体错误原因，请保留任务 ID 供排查。
    </p>
    <details v-if="job?.failed_records?.length" :open="!isPartialCompleted && !isAutoRetryActive">
      <summary>失败原因（{{ job.failed_records.length }} 项）</summary>
      <ul>
        <li v-for="(failure, index) in job.failed_records" :key="index">
          <strong>{{ failure.rule_id || (failure.error_phase === 'material_capture' ? '病历资料准备' : '任务执行') }}</strong>
          <span>{{
            failure.error_category ? errorLabel(failure.error_category) : failure.reason_code === 'model_transport_error' ? '模型请求失败' : '执行未完成'
          }}</span>
          <span>{{ retryLabel(failure.retryable) }}</span>
          <code v-if="failure.reason_code">{{ failure.reason_code }}</code>
          <span v-if="failure.error_phase">阶段：{{ failure.error_phase }}</span>
          <span v-if="!failure.reason_code">未返回受控错误码</span>
        </li>
      </ul>
    </details>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import type { SichuanBatchJob } from '../types'
import {
  formatBatchCount,
  getBatchJobRetryMessage,
  isBatchJobAutoRetryRecovered,
  isBatchJobPartialCompleted,
  isBatchJobPollingActive,
  resolveBatchJobDisplayStatus,
  resolveBatchJobSummaryCounts,
} from '../utils/batchJobStatus'

const props = defineProps<{ job?: SichuanBatchJob | null }>()

const showSummary = computed(
  () => props.job?.status === 'failed' && !isBatchJobAutoRetryRecovered(props.job),
)
const isAutoRetryActive = computed(() => isBatchJobPollingActive(props.job))
const isPartialCompleted = computed(() => isBatchJobPartialCompleted(props.job))
const displayStatus = computed(() => resolveBatchJobDisplayStatus(props.job))
const counts = computed(() => resolveBatchJobSummaryCounts(props.job))
const materialFailure = computed(() => props.job?.summary?.material_failure)

const summaryCardClass = computed(() => {
  if (isAutoRetryActive.value) return 'batch-task-failure--retrying'
  return isPartialCompleted.value ? 'batch-task-failure--partial' : 'batch-task-failure--failed'
})

const headingText = computed(() => {
  if (isAutoRetryActive.value) return displayStatus.value.label
  return isPartialCompleted.value ? '质控部分完成' : '任务执行失败'
})

const recordSummaryLine = computed(() => {
  const c = counts.value
  if (isAutoRetryActive.value) {
    return getBatchJobRetryMessage(props.job) || '系统正在自动补跑失败项，已保存的结果不会被覆盖。'
  }
  if (isPartialCompleted.value) {
    const parts: string[] = []
    if (c.totalRecords !== null && c.processedRecords !== null) {
      parts.push(`已处理 ${formatBatchCount(c.processedRecords)}/${formatBatchCount(c.totalRecords)} 份`)
    } else if (c.totalRecords !== null) {
      parts.push(`共 ${formatBatchCount(c.totalRecords)} 份病历`)
    }
    if (c.completeRecords !== null) {
      parts.push(`${formatBatchCount(c.completeRecords)} 份结果齐全`)
    }
    if (c.partialRecords !== null && c.partialRecords > 0) {
      parts.push(`${formatBatchCount(c.partialRecords)} 份部分完成`)
    }
    if (c.materialFailedRecords !== null && c.materialFailedRecords > 0) {
      parts.push(`${formatBatchCount(c.materialFailedRecords)} 份病历资料准备失败`)
    }
    return parts.length > 0
      ? `质控部分完成。${parts.join('，')}。`
      : '质控部分完成。可查看已保存结果。'
  }
  if (c.executableResultCount === 0) {
    const failedPart =
      c.failedRuleCount !== null && c.failedRuleCount > 0
        ? `，${formatBatchCount(c.failedRuleCount)} 项未完成`
        : ''
    return `正式启用规则已返回 0 项，尚无有效结果${failedPart}；失败项未形成临床结论。`
  }
  if (c.completedRuleCount === 0) {
    return '尚无有效结果；失败项未形成临床结论。'
  }
  const failedPart =
    c.failedRuleCount !== null && c.failedRuleCount > 0
      ? `（${formatBatchCount(c.failedRuleCount)} 项未完成）`
      : ''
  return `任务未能形成可确认的有效结果${failedPart}；失败项未形成临床结论。`
})

const ruleSummaryLine = computed(() => {
  if (!isPartialCompleted.value) return ''
  const c = counts.value
  const failedText =
    c.failedRuleCount !== null ? `，${formatBatchCount(c.failedRuleCount)} 项未完成` : ''
  if (
    c.executionRuleCount !== null &&
    c.executionRuleCount > 0 &&
    c.expectedExecutableRuleCount !== null &&
    c.executableResultCount !== null
  ) {
    return `正式启用 ${formatBatchCount(c.executionRuleCount)} 条规则，应返回 ${formatBatchCount(c.expectedExecutableRuleCount)} 个规则项，正式启用规则已返回 ${formatBatchCount(c.executableResultCount)} 项${failedText}。`
  }
  if (c.executableResultCount !== null) {
    return `正式启用规则已返回 ${formatBatchCount(c.executableResultCount)} 项${failedText}。`
  }
  if (c.completedRuleCount !== null) {
    return `已保存 ${formatBatchCount(c.completedRuleCount)} 条规则记录${failedText}（未区分暂停占位）。`
  }
  if (c.failedRuleCount !== null && c.failedRuleCount > 0) {
    return `${formatBatchCount(c.failedRuleCount)} 项未完成，失败项未形成临床结论。`
  }
  return ''
})

const issueSummaryLine = computed(() => {
  if (!isPartialCompleted.value) return ''
  const c = counts.value
  if (c.confirmedIssueCount === null) return ''
  return c.confirmedIssueCount > 0
    ? `确定问题 ${formatBatchCount(c.confirmedIssueCount)} 条，可查看问题明细。`
    : '确定问题 0 条。'
})

const errorLabels: Record<string, string> = {
  execution_contract: '任务冻结合同不满足', execution_timeout: '规则执行超时',
  model_timeout: '模型请求超时', model_connection: '模型连接失败',
  model_rate_limit: '模型服务限流', model_unavailable: '模型服务暂不可用',
  model_request: '模型请求被拒绝', model_configuration: '模型配置不可用',
  model_output: '模型响应不符合合同', privacy_guard: '隐私保护检查未通过',
  model_context: '模型输入超出上下文限制', material: '病历资料准备失败',
}
function errorLabel(category?: string) {
  return category && Object.prototype.hasOwnProperty.call(errorLabels, category) ? errorLabels[category] : '执行未完成'
}
function retryLabel(retryable?: boolean) {
  return retryable === true ? '具备自动重试条件，是否执行以任务计划为准'
    : retryable === false ? '不会自动重试，处理原因后可另行发起新尝试'
      : '自动重试属性未确认'
}
</script>

<style scoped src="./BatchTaskFailureSummary.css"></style>
