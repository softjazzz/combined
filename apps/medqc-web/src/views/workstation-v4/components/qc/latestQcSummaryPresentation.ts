/**
 * 病历最新质控摘要的展示口径（运行/终末病历质控列表与病历池预览共用）。
 * 只把后端 latest_qc_summary 的状态计数翻译为界面文案，不重新判定状态。
 */
import { CAPTURE_FAILED_NOTICE, formatSingleRecordExecutionCounts, MATERIAL_PREPARATION_FAILED_LABEL } from '../../customer-sample-validation/single-record-result-model'
import { QC_RESULT_STATUS_LABELS } from '../../utils/qcResultStatusLabels'
import { parseQcTaskTime, shanghaiQcTaskTimeParts } from '../../utils/qcTaskTime'
import type { QcSummaryLoadState, RecordLatestQcSummary } from '../../types'
import type { QcRecordResultRow } from './QcRecordResultTable.vue'

export function statusCount(statusCounts: Record<string, number>, status: string): number {
  const value = Number(statusCounts[status] || 0)
  return Number.isFinite(value) && value > 0 ? value : 0
}

export function formatQcCompletedAt(value?: string | null): string {
  const date = parseQcTaskTime(value)
  if (!date) return '—'
  const { year, month, day, hour, minute } = shanghaiQcTaskTimeParts(date)
  return `${year}-${month}-${day} ${hour}:${minute}`
}

export interface ResolveResultPresentationOptions {
  confirmedOnly?: boolean
}

export function resolveResultPresentation(
  summary?: RecordLatestQcSummary,
  summaryState?: QcSummaryLoadState,
  options?: ResolveResultPresentationOptions,
): Pick<QcRecordResultRow, 'resultStatus' | 'resultLabel' | 'issueSummary' | 'latestQcTime'> {
  const confirmedOnly = options?.confirmedOnly === true
  if (!summary) {
    if (summaryState === 'pending') {
      return {
        resultStatus: 'unknown',
        resultLabel: '质控摘要加载中',
        issueSummary: '质控摘要加载中',
        latestQcTime: '—',
      }
    }
    if (summaryState === 'unavailable') {
      return {
        resultStatus: 'unknown',
        resultLabel: '质控摘要暂不可用',
        issueSummary: '质控摘要暂不可用',
        latestQcTime: '—',
      }
    }
    return {
      resultStatus: 'not-run',
      resultLabel: '未质控',
      issueSummary: '暂无结果',
      latestQcTime: '—',
    }
  }

  if (!confirmedOnly && summary.status === 'technical_error' && summary.failureStage) {
    return {
      resultStatus: 'technical-error',
      resultLabel: MATERIAL_PREPARATION_FAILED_LABEL,
      issueSummary: CAPTURE_FAILED_NOTICE,
      latestQcTime: formatQcCompletedAt(summary.completedAt),
    }
  }

  if (confirmedOnly) {
    if (summary.status === 'not_run' || !summary.status) {
      return {
        resultStatus: 'not-run',
        resultLabel: '未质控',
        issueSummary: '暂无结果',
        latestQcTime: '—',
      }
    }
    const confirmedIssues = statusCount(summary.statusCounts || {}, 'non_compliant')
    if (confirmedIssues > 0) {
      return {
        resultStatus: 'priority',
        resultLabel: `确定问题 ${confirmedIssues}`,
        issueSummary: `确定问题 ${confirmedIssues}`,
        latestQcTime: formatQcCompletedAt(summary.completedAt),
      }
    }
    if (
      summary.status === 'failed' ||
      summary.status === 'technical_error' ||
      summary.executionStatus === 'failed' ||
      summary.executionStatus === 'partial_failed'
    ) {
      const hasResults =
        summary.executionStatus === 'partial_failed' &&
        (summary.status === 'ready' ||
          (summary.executableResultCount ?? summary.completedRuleCount ?? summary.totalRuleCount ?? 0) > 0)
      if (hasResults) {
        return {
          resultStatus: 'completed',
          resultLabel: '已合规',
          issueSummary: '未见确定问题',
          latestQcTime: formatQcCompletedAt(summary.completedAt),
        }
      }
      return {
        resultStatus: 'unknown',
        resultLabel: '本次结果暂不可查看',
        issueSummary: '本次结果暂不可查看',
        latestQcTime: formatQcCompletedAt(summary.completedAt),
      }
    }
    if (summary.status === 'ready') {
      return {
        resultStatus: 'completed',
        resultLabel: '已合规',
        issueSummary: '未见确定问题',
        latestQcTime: formatQcCompletedAt(summary.completedAt),
      }
    }
    return {
      resultStatus: 'not-run',
      resultLabel: '未质控',
      issueSummary: '暂无结果',
      latestQcTime: '—',
    }
  }

  const statusCounts = summary.statusCounts || {}
  const nonCompliant = statusCount(statusCounts, 'non_compliant')
  const dataGap = statusCount(statusCounts, 'data_gap')
  const uncertain = statusCount(statusCounts, 'uncertain')
  if (summary.executionStatus === 'partial_failed' && summary.executableResultCount !== 0) {
    return {
      resultStatus: 'technical-error', resultLabel: '质控部分完成',
      issueSummary: [
        '质控部分完成',
        formatSingleRecordExecutionCounts({
          incomplete: true,
          enabled: summary.executionRuleCount ?? null,
          returned: summary.executableResultCount ?? null,
          paused: summary.pausedPlaceholderCount ?? null,
          expected: null,
          saved: summary.totalRuleCount ?? null,
          failed: summary.failedRuleCount ?? null,
        }),
        nonCompliant ? `${QC_RESULT_STATUS_LABELS.non_compliant} ${nonCompliant}` : '',
        dataGap ? `${QC_RESULT_STATUS_LABELS.data_gap} ${dataGap}` : '',
        uncertain ? `${QC_RESULT_STATUS_LABELS.uncertain} ${uncertain}` : '',
      ].filter(Boolean).join(' · '),
      latestQcTime: formatQcCompletedAt(summary.completedAt),
    }
  }
  if (
    summary.status === 'failed' ||
    summary.executionStatus === 'failed' ||
    (summary.executionStatus === 'partial_failed' && summary.executableResultCount === 0)
  ) {
    return {
      resultStatus: 'technical-error', resultLabel: '执行失败',
      issueSummary: `执行失败 · ${summary.failedRuleCount || 0} 项失败，尚无有效结果`,
      latestQcTime: formatQcCompletedAt(summary.completedAt),
    }
  }
  if (summary.status === 'technical_error') {
    return {
      resultStatus: 'technical-error',
      resultLabel: QC_RESULT_STATUS_LABELS.technical_error,
      issueSummary: '请复核结果交付',
      latestQcTime: '—',
    }
  }
  if (summary.status !== 'ready') {
    return {
      resultStatus: 'not-run',
      resultLabel: '未质控',
      issueSummary: '暂无结果',
      latestQcTime: '—',
    }
  }

  const technicalError = statusCount(statusCounts, 'technical_error')
  const rawSummary = summary as unknown as Record<string, unknown>
  const scoreDisplay =
    typeof rawSummary.scoreDisplay === 'string'
      ? rawSummary.scoreDisplay.trim()
      : typeof rawSummary.score_display === 'string'
        ? rawSummary.score_display.trim()
        : ''
  const issueSummary =
    [
      scoreDisplay,
      nonCompliant > 0 ? `${QC_RESULT_STATUS_LABELS.non_compliant} ${nonCompliant}` : '',
      dataGap > 0 ? `${QC_RESULT_STATUS_LABELS.data_gap} ${dataGap}` : '',
      uncertain > 0 ? `${QC_RESULT_STATUS_LABELS.uncertain} ${uncertain}` : '',
      technicalError > 0 ? `${QC_RESULT_STATUS_LABELS.technical_error} ${technicalError}` : '',
    ]
      .filter(Boolean)
      .join(' · ') || '未发现确定问题'

  if (nonCompliant > 0) {
    return {
      resultStatus: 'priority',
      resultLabel: `${QC_RESULT_STATUS_LABELS.non_compliant} ${nonCompliant}`,
      issueSummary,
      latestQcTime: formatQcCompletedAt(summary.completedAt),
    }
  }
  if (dataGap > 0) {
    return {
      resultStatus: 'data-gap',
      resultLabel: QC_RESULT_STATUS_LABELS.data_gap,
      issueSummary,
      latestQcTime: formatQcCompletedAt(summary.completedAt),
    }
  }
  if (uncertain > 0) {
    return {
      resultStatus: 'uncertain',
      resultLabel: QC_RESULT_STATUS_LABELS.uncertain,
      issueSummary,
      latestQcTime: formatQcCompletedAt(summary.completedAt),
    }
  }
  return {
    resultStatus: 'completed',
    resultLabel: '已完成',
    issueSummary,
    latestQcTime: formatQcCompletedAt(summary.completedAt),
  }
}
