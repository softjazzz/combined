/**
 * 质控记录列表的客户视图展示模型（2026-10-23 改版）。
 *
 * 只做装配：状态与进度沿用 buildBatchJobPresentation。列表走后端概览接口（view=overview），
 * 不读取、也不展示任何结果计数或结论；结果在“查看结果”抽屉里看。
 */
import type { SichuanBatchJob } from '@/views/workstation-v4/semantic-rules/types'
import { isBatchJobAutoRetryRecovered, isBatchJobPartialCompleted } from '@/views/workstation-v4/semantic-rules/utils/batchJobStatus'
import { parseQcTaskTime, shanghaiQcTaskTimeParts } from '../utils/qcTaskTime'
import { buildBatchJobPresentation } from './batchJobPresentation'

export type TaskHistoryTone = 'info' | 'success' | 'warning' | 'danger' | 'neutral'

export type TaskHistoryRow = {
  id: string
  title: string
  statusLabel: string
  statusTone: TaskHistoryTone
  isRunning: boolean
  isCompleted: boolean
  // 已完成或未全部完成但已有结果：可导出、可复核。
  canExport: boolean
  metaText: string
  dateKey: string
  timeText: string
  progressPercent: number
  progressText: string
  // 非执行中任务的一句话说明：完成时间与用时，或失败、取消的提示。
  detailText: string
  detailTone: 'muted' | 'warning' | 'danger'
}

export type TaskHistoryGroup = { key: string; label: string; rows: TaskHistoryRow[] }

function dateKeyOf(date: Date) {
  const { year, month, day } = shanghaiQcTaskTimeParts(date)
  return `${year}-${month}-${day}`
}

function clockText(date: Date) {
  const { hour, minute } = shanghaiQcTaskTimeParts(date)
  return `${hour}:${minute}`
}

/** 用时：不足 1 分钟按秒，不足 1 小时按“分 秒”，否则按“小时 分”。 */
export function formatDuration(seconds: number): string {
  const total = Math.max(0, Math.round(seconds))
  if (total < 60) return `${total} 秒`
  if (total < 3600) {
    const rest = total % 60
    return rest ? `${Math.floor(total / 60)} 分 ${rest} 秒` : `${total / 60} 分钟`
  }
  const minutes = Math.floor((total % 3600) / 60)
  return minutes ? `${Math.floor(total / 3600)} 小时 ${minutes} 分` : `${total / 3600} 小时`
}

/** 任务名去掉末尾的“(68条规则)”，范围另在元信息里写明。 */
export function cleanTaskTitle(name: string): string {
  const text = String(name || '')
    .replace(/\s*[（(]\s*\d+\s*条规则\s*[)）]\s*$/u, '')
    .trim()
  return text || '质控任务'
}

function resolveTone(
  status: string,
  isRunning: boolean,
  partialFailure: boolean,
  autoRetryRecovered: boolean,
): TaskHistoryTone {
  if (isRunning || status === 'queued') return 'info'
  if (autoRetryRecovered || status === 'completed') return 'success'
  if (partialFailure) return 'warning'
  if (status === 'failed') return 'danger'
  return 'neutral'
}

export function buildTaskHistoryRow(job: SichuanBatchJob, confirmedResultsOnly = false): TaskHistoryRow {
  const base = buildBatchJobPresentation(job, { confirmedResultsOnly })
  const summary = (job.summary || {}) as Record<string, unknown>
  const status = base.normalizedStatus
  const autoRetryRecovered = isBatchJobAutoRetryRecovered(job)
  // 概览接口只告知“失败任务是否已有结果”；完整详情接口仍可给出 partial_failed。
  const legacySaved = status === 'failed' && !base.isRunning && !autoRetryRecovered &&
    !summary.execution_status && summary.executable_result_count == null && job.has_results === true
  const partialFailure = isBatchJobPartialCompleted(job) || legacySaved
  const created = parseQcTaskTime(job.created_at)
  const finished = parseQcTaskTime(job.finished_at)
  const started = parseQcTaskTime(job.started_at) || created
  const ruleCount = Number(job.customer_rule_count || summary.customer_rule_count || 0)
  const scopeText =
    base.scopeText.startsWith('选定') || ruleCount <= 0
      ? base.scopeText
      : `全量 ${ruleCount} 个质控点`
  const metaParts = [
    created ? `${clockText(created)} 发起` : '',
    base.recordCount > 0 ? `${base.recordCount} 份病历` : '',
    scopeText,
  ].filter(Boolean)

  let detailText = ''
  let detailTone: TaskHistoryRow['detailTone'] = 'muted'
  if (confirmedResultsOnly && status === 'failed') {
    detailText = ''
  } else if (autoRetryRecovered) {
    detailText = '失败项已自动补跑完成，全部结果已齐备'
    detailTone = 'muted'
  } else if (status === 'failed' && !base.isRunning) {
    if (partialFailure) {
      detailText = '查看原因及已有结果'
      detailTone = 'warning'
    } else {
      detailText = '查看失败原因'
      detailTone = 'danger'
    }
  } else if (status === 'canceled') {
    detailText = '任务已取消，已返回的结果仍可查看'
  } else if (status === 'completed') {
    const seconds =
      finished && started ? (finished.getTime() - started.getTime()) / 1000 : Number.NaN
    const waitingSeconds = created && started ? (started.getTime() - created.getTime()) / 1000 : 0
    detailText = [
      finished ? `${clockText(finished)} 完成` : '已完成',
      waitingSeconds >= 60 ? `等待 ${formatDuration(waitingSeconds)}` : '',
      Number.isFinite(seconds) && seconds >= 0 ? `执行 ${formatDuration(seconds)}` : '',
    ]
      .filter(Boolean)
      .join(' · ')
  }

  const completed = Math.min(base.completedRecordCount, base.recordCount)
  return {
    id: job.id,
    title: cleanTaskTitle(String(job.rule_name || base.ruleSetText)),
    statusLabel: legacySaved && !confirmedResultsOnly ? '未全部完成' : base.statusLabel,
    statusTone: confirmedResultsOnly && status === 'failed'
      ? 'neutral'
      : resolveTone(status, base.isRunning, partialFailure, autoRetryRecovered),
    isRunning: base.isRunning || status === 'queued',
    isCompleted: status === 'completed' || autoRetryRecovered,
    canExport: !confirmedResultsOnly && (status === 'completed' || autoRetryRecovered || partialFailure),
    metaText: metaParts.join(' · '),
    dateKey: created ? dateKeyOf(created) : '',
    timeText: created ? clockText(created) : '',
    progressPercent: base.progressPercent,
    progressText:
      base.recordCount > 0
        ? `已完成 ${completed} / ${base.recordCount} 份 · ${base.progressPercent}%`
        : status === 'queued'
          ? '排队中，等待执行'
          : `进度 ${base.progressPercent}%`,
    detailText,
    detailTone,
  }
}

/** 按发起日期分组：今天 / 昨天 / M月D日；无日期的放最后。 */
export function groupTaskHistoryRows(rows: TaskHistoryRow[], now = new Date()): TaskHistoryGroup[] {
  const today = dateKeyOf(now)
  const yesterday = dateKeyOf(new Date(now.getTime() - 24 * 60 * 60 * 1000))
  const groups: TaskHistoryGroup[] = []
  for (const row of rows) {
    const key = row.dateKey || 'unknown'
    let group = groups.find((item) => item.key === key)
    if (!group) {
      const [, month, day] = key.split('-')
      const dateText = month && day ? `${Number(month)}月${Number(day)}日` : ''
      const label =
        key === today
          ? `今天 · ${dateText}`
          : key === yesterday
            ? `昨天 · ${dateText}`
            : dateText || '发起时间未知'
      group = { key, label, rows: [] }
      groups.push(group)
    }
    group.rows.push(row)
  }
  return groups
}
