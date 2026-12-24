/**
 * 批量质控结果“客户视图”的展示模型（2026-10-23 改版）。
 *
 * 只做装配：状态、结论、证据、建议均来自既有的结果项与文案函数，本模块不重判、不改写临床事实。
 * 病历以客户安全引用 record_ref 分组，可读标识（住院号、科室等）来自结果页身份回查接口。
 */
import type { BatchJobRecordIdentity } from '@/services/sichuan-rule-workspace-service'

import {
  evaluateCaseCoverageSummary,
  projectSevenState,
  resolveDedupDecision,
  type AuthoritativeDedupContext,
  type CaseCoverageSummary,
  type SevenStateCode,
  type SevenStateInput,
  type SevenStateProjection,
} from '@/domain/customer-qc/sevenStateProjection'
import { AI_REVIEW_LABELS, isAiSuggestion } from '@/domain/customer-qc/status-policy'
import { QC_RESULT_STATUS_LABELS } from '@/views/workstation-v4/utils/qcResultStatusLabels'

export type ReviewStatusKey =
  | keyof typeof AI_REVIEW_LABELS
  | 'non_compliant'
  | 'data_gap'
  | 'manual_review'
  | 'evaluation_pending'
  | 'technical_error'
  | 'compliant'
  | 'not_applicable'
  | 'paused'

export const REVIEW_STATUS_ORDER: ReviewStatusKey[] = [
  'non_compliant',
  'data_gap',
  'manual_review',
  'evaluation_pending',
  'technical_error',
  'ai_suggested_non_compliant',
  'ai_suggested_compliant',
  'compliant',
  'not_applicable',
  'paused',
]

export const REVIEW_STATUS_LABELS: Record<ReviewStatusKey, string> = {
  ...AI_REVIEW_LABELS,
  non_compliant: '不合规',
  data_gap: QC_RESULT_STATUS_LABELS.data_gap,
  manual_review: QC_RESULT_STATUS_LABELS.uncertain,
  evaluation_pending: QC_RESULT_STATUS_LABELS.evaluation_pending,
  technical_error: QC_RESULT_STATUS_LABELS.technical_error,
  compliant: QC_RESULT_STATUS_LABELS.compliant,
  not_applicable: QC_RESULT_STATUS_LABELS.not_applicable,
  paused: '暂停占位',
}

export const REVIEW_STATUS_TONES: Record<
  ReviewStatusKey,
  'danger' | 'warning' | 'success' | 'info' | 'neutral'
> = {
  ai_suggested_non_compliant: 'warning',
  ai_suggested_compliant: 'neutral',
  non_compliant: 'danger',
  data_gap: 'warning',
  manual_review: 'info',
  evaluation_pending: 'info',
  technical_error: 'danger',
  compliant: 'success',
  not_applicable: 'neutral',
  paused: 'neutral',
}

/** 规则编号第二段为章节号；按章节归入客户熟悉的大类（与 0609 质控点章节一致）。 */
const RULE_CHAPTER_NAMES: Record<string, string> = {
  '01': '入院记录与首次病程',
  '02': '上级医师查房',
  '03': '会诊',
  '04': '手术与麻醉',
  '05': '抗菌药物',
  '06': '检查检验',
  '07': '输血',
  '08': '出院记录',
  '09': '抢救与死亡讨论',
  '10': '交接班、转科与有创操作',
  '11': '知情同意',
  '12': '病程内容',
}

export type ReviewEvidence = { key: string; source: string; time: string; quote: string }

export type ReviewItem = {
  key: string
  ruleCode: string
  title: string
  status: ReviewStatusKey
  chapter: string
  summary: string
  suggestion: string
  evidence: ReviewEvidence[]
  businessStatusCode?: SevenStateCode | null
  businessStatusLabel?: string
  businessReasonSummary?: string
  dedupNote?: string
  dedupEvidenceNote?: string
}

export type ReviewChapterGroup = { chapter: string; items: ReviewItem[] }

export type ReviewRecord = {
  key: string
  sequence: number
  title: string
  department: string
  inpatientNo: string
  doctor: string
  admissionDate: string
  dischargeDate: string
  counts: Record<ReviewStatusKey, number>
  failedCount: number
  items: ReviewItem[]
  coverageSummary?: CaseCoverageSummary | null
}

export type TopIssueRule = { ruleCode: string; title: string; recordCount: number }

export function reviewStatusFromSevenState(
  projection: SevenStateProjection,
  fallbackStatus?: string,
): ReviewStatusKey {
  if (fallbackStatus && isAiSuggestion(fallbackStatus) && projection.code === 'S05') {
    return fallbackStatus
  }
  switch (projection.code) {
    case 'S01':
      return 'compliant'
    case 'S02':
      return 'non_compliant'
    case 'S03':
      return 'not_applicable'
    case 'S04':
      return 'data_gap'
    case 'S05':
      return 'manual_review'
    case 'S06':
      return 'evaluation_pending'
    case 'S07':
      return 'technical_error'
    default:
      return projection.key === 'not_executed' ? 'paused' : 'data_gap'
  }
}

export function reviewStatusOf(input: string | SevenStateInput): ReviewStatusKey {
  if (input && typeof input === 'object') {
    const rawStatus = String(input.status || input.result_status || '').trim().toLowerCase()
    const proj = projectSevenState(input)
    return reviewStatusFromSevenState(proj, rawStatus)
  }
  const normalized = String(input || '').trim().toLowerCase()
  if (isAiSuggestion(normalized)) return normalized
  if (normalized === 'non_compliant') return 'non_compliant'
  // 与服务端 paused_placeholder_count 一致，技术异常、需人工复核、暂未到评价时点严格分离。
  if (normalized === 'not_executed') return 'paused'
  if (normalized === 'data_gap' || normalized === 'insufficient_data') return 'data_gap'
  if (normalized === 'evaluation_pending') return 'evaluation_pending'
  if (
    [
      'technical_error',
      'technical_failure',
      'failed',
      'error',
      'technical_error_internal',
      'rejected_by_system',
    ].includes(normalized)
  ) {
    return 'technical_error'
  }
  if (['uncertain', 'evaluation_unknown', 'manual_review'].includes(normalized)) {
    return 'manual_review'
  }
  if (normalized === 'compliant') return 'compliant'
  if (normalized === 'not_applicable') return 'not_applicable'
  return reviewStatusFromSevenState(projectSevenState({ status: normalized }))
}

function isSevenStateLike(value: unknown): value is SevenStateInput {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const rec = value as Record<string, unknown>
  return (
    typeof rec.status === 'string' ||
    typeof rec.result_status === 'string' ||
    typeof rec.reason_code === 'string' ||
    typeof rec.business_status_code === 'string'
  )
}

export function enrichReviewItemWithSevenState(
  reviewItem: ReviewItem,
  rawItem: SevenStateInput | undefined,
  recordRawItems: readonly SevenStateInput[] = [],
  authoritativeDedup?: AuthoritativeDedupContext | null,
): ReviewItem {
  if (!rawItem) return reviewItem
  const projection = projectSevenState(rawItem)
  const rawStatus = String(rawItem.status || rawItem.result_status || '').trim().toLowerCase()
  const mappedStatus = reviewStatusFromSevenState(projection, rawStatus)
  const dedup = resolveDedupDecision(
    rawItem,
    recordRawItems.length ? recordRawItems : [rawItem],
    authoritativeDedup,
  )
  return {
    ...reviewItem,
    status: mappedStatus,
    businessStatusCode: projection.code,
    businessStatusLabel: projection.label,
    businessReasonSummary: projection.reasonSummary,
    dedupNote: dedup.suppressed ? dedup.suppressionNote : '',
    dedupEvidenceNote: !dedup.suppressed ? dedup.dedupEvidenceNote : '',
  }
}

export function ruleChapterName(ruleCode: string): string {
  const chapter = String(ruleCode || '').split('-')[1] || ''
  return RULE_CHAPTER_NAMES[chapter] || '其他'
}

/** 质控点名称来自客户原文，去掉末尾标点即可展示。 */
export function cleanRuleTitle(name: string): string {
  return (
    String(name || '')
      .trim()
      .replace(/[；;。，,\s]+$/u, '') || '未命名质控点'
  )
}

export function emptyReviewCounts(): Record<ReviewStatusKey, number> {
  return {
    non_compliant: 0,
    data_gap: 0,
    manual_review: 0,
    evaluation_pending: 0,
    technical_error: 0,
    compliant: 0,
    not_applicable: 0,
    paused: 0,
    ai_suggested_non_compliant: 0,
    ai_suggested_compliant: 0,
  }
}

function formatDate(value: string): string {
  const text = String(value || '').trim()
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(text)
  return match ? `${match[1]}-${match[2]}-${match[3]}` : text
}

export function buildReviewRecords<T>(
  items: T[],
  options: {
    recordKey: (item: T) => string
    toReviewItem: (item: T) => ReviewItem
    identities: Map<string, BatchJobRecordIdentity>
    failedRecordRefs?: readonly string[]
  },
): ReviewRecord[] {
  const groupedRaw = new Map<string, T[]>()
  // 先用本轮已授权病例范围建立完整入口，避免仅含确定问题的 items 投影挡住零问题病例。
  for (const recordRef of options.identities.keys()) {
    const key = String(recordRef || '').trim()
    if (key && !groupedRaw.has(key)) groupedRaw.set(key, [])
  }
  const failedCounts = new Map<string, number>()
  for (const rawRef of options.failedRecordRefs || []) {
    const key = String(rawRef || '').trim()
    if (!key) continue
    if (!groupedRaw.has(key)) groupedRaw.set(key, [])
    failedCounts.set(key, (failedCounts.get(key) || 0) + 1)
  }
  for (const item of items) {
    const key = options.recordKey(item)
    if (!groupedRaw.has(key)) groupedRaw.set(key, [])
    groupedRaw.get(key)?.push(item)
  }
  const records = Array.from(groupedRaw.entries()).map(([key, rawItems], index) => {
    const identity = options.identities.get(key)
    const sequence = identity?.sequence || index + 1
    const sevenStateRawItems = rawItems.filter(isSevenStateLike)
    const reviewItems = rawItems.map((raw) => {
      const base = options.toReviewItem(raw)
      return isSevenStateLike(raw)
        ? enrichReviewItemWithSevenState(base, raw, sevenStateRawItems)
        : base
    })
    const counts = emptyReviewCounts()
    for (const item of reviewItems) counts[item.status] += 1
    return {
      key,
      sequence,
      title: `病历 ${String(sequence).padStart(2, '0')}`,
      department: identity?.department || '',
      inpatientNo: identity?.inpatient_no || '',
      doctor: identity?.doctor || '',
      admissionDate: formatDate(identity?.admission_date || ''),
      dischargeDate: formatDate(identity?.discharge_date || ''),
      counts,
      failedCount: failedCounts.get(key) || 0,
      items: reviewItems,
      coverageSummary: sevenStateRawItems.length
        ? evaluateCaseCoverageSummary(sevenStateRawItems)
        : null,
    }
  })
  // 问题多的病历排前；同数按任务中的病历顺序。
  return records.sort(
    (left, right) =>
      right.counts.non_compliant - left.counts.non_compliant || left.sequence - right.sequence,
  )
}

/** 同一病历的条目按章节分组，章节按规则编号顺序，组内问题项在前。 */
export function groupByChapter(items: ReviewItem[]): ReviewChapterGroup[] {
  const groups = new Map<string, ReviewItem[]>()
  const sorted = [...items].sort((left, right) => left.ruleCode.localeCompare(right.ruleCode))
  for (const item of sorted) {
    if (!groups.has(item.chapter)) groups.set(item.chapter, [])
    groups.get(item.chapter)?.push(item)
  }
  return Array.from(groups.entries()).map(([chapter, chapterItems]) => ({
    chapter,
    items: chapterItems,
  }))
}

/** 问题最多的质控点：按“涉及几份病历”计数，同一病历同一质控点只计一次。 */
export function buildTopIssueRules(records: ReviewRecord[]): TopIssueRule[] {
  const byRule = new Map<string, { title: string; records: Set<string> }>()
  for (const record of records) {
    for (const item of record.items) {
      if (item.status !== 'non_compliant') continue
      const entry = byRule.get(item.ruleCode) || { title: item.title, records: new Set<string>() }
      entry.records.add(record.key)
      byRule.set(item.ruleCode, entry)
    }
  }
  return Array.from(byRule.entries())
    .map(([ruleCode, entry]) => ({ ruleCode, title: entry.title, recordCount: entry.records.size }))
    .sort(
      (left, right) =>
        right.recordCount - left.recordCount || left.ruleCode.localeCompare(right.ruleCode),
    )
}
