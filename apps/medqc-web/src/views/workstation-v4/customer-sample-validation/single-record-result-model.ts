import { isAiSuggestion } from '@/domain/customer-qc/status-policy'
import {
  projectSevenState,
  resolveDedupDecision,
  type AuthoritativeDedupContext,
  type AuthoritativeDedupEvidenceNote,
  type AuthoritativeSuppressedDeduction,
  type SevenStateCode,
  type SevenStateKey,
} from '@/domain/customer-qc/sevenStateProjection'
import { QC_RESULT_STATUS_LABELS } from '../utils/qcResultStatusLabels'
import type { QcMaterialFailureStage } from '../types'
export type SingleRecordQcStatus =
  | 'non_compliant'
  | 'ai_suggested_non_compliant'
  | 'technical_error'
  | 'evaluation_unknown'
  | 'uncertain'
  | 'data_gap'
  | 'not_applicable'
  | 'compliant'
  | 'ai_suggested_compliant'
  | 'not_executed'
  | string

export interface SingleRecordQcEvidence {
  source_ref: string
  source_type?: string
  source_label?: string
  field_path?: string
  record_time?: string
  /** 单病历已授权读取时才会返回；由后端按 source_ref 精确解析。 */
  evidence_excerpt?: string
  excerpt_kind?: '字段级依据' | '文书级依据' | string
  recommendation_index?: number
  evidence_role?: 'opinion' | 'execution'
}

function isSafeRecommendationEvidenceRef(
  value: unknown,
): value is { source_type: string; source_ref: string } {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const ref = value as Record<string, unknown>
  return (
    typeof ref.source_type === 'string' &&
    ref.source_type.trim().length > 0 &&
    typeof ref.source_ref === 'string' &&
    /^src_[0-9a-f]{24}$/i.test(ref.source_ref.trim()) &&
    !Object.prototype.hasOwnProperty.call(ref, 'source_document_id')
  )
}

function isLegacySafeEvidenceRef(
  value: unknown,
): value is { source_type?: string; source_ref: string } {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const evidence = value as Record<string, unknown>
  return (
    typeof evidence.source_ref === 'string' &&
    /^[a-z0-9][a-z0-9:_-]{1,127}$/i.test(evidence.source_ref.trim()) &&
    !Object.prototype.hasOwnProperty.call(evidence, 'source_document_id')
  )
}

export function recommendationEvidenceForSingleRecord(
  item: Pick<SingleRecordQcResultItem, 'rule_id' | 'customer_display_facts' | 'evidence'>,
): SingleRecordQcEvidence[] {
  if (
    !['LX0609-03-01-01', 'LX0609-03-01-04'].includes(
      String(item.rule_id || '')
        .trim()
        .toUpperCase(),
    )
  ) {
    return Array.isArray(item.evidence) ? item.evidence.slice(0, 8) : []
  }
  const facts = item.customer_display_facts
  const entries =
    facts && typeof facts === 'object' && !Array.isArray(facts)
      ? (facts as Record<string, unknown>).recommendation_evidence
      : undefined
  const rows: SingleRecordQcEvidence[] = []
  const seen = new Set<string>()
  if (Array.isArray(entries)) {
    for (const entry of entries) {
      if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue
      const record = entry as Record<string, unknown>
      const recommendationIndex = record.recommendation_index
      if (
        typeof recommendationIndex !== 'number' ||
        !Number.isInteger(recommendationIndex) ||
        recommendationIndex < 1
      )
        continue
      for (const [evidenceRole, field] of [
        ['opinion', 'opinion_evidence'],
        ['execution', 'execution_evidence'],
      ] as const) {
        const refs = record[field]
        if (!Array.isArray(refs)) continue
        for (const ref of refs) {
          if (!isSafeRecommendationEvidenceRef(ref)) continue
          const sourceType = ref.source_type.trim()
          const sourceRef = ref.source_ref.trim()
          const identity = `${sourceType.toLowerCase()}|${sourceRef}|${recommendationIndex}|${evidenceRole}`
          if (seen.has(identity)) continue
          seen.add(identity)
          rows.push({
            source_ref: sourceRef,
            source_type: sourceType,
            recommendation_index: recommendationIndex,
            evidence_role: evidenceRole,
          })
        }
      }
    }
  }
  for (const evidence of Array.isArray(item.evidence) ? item.evidence : []) {
    if (!isLegacySafeEvidenceRef(evidence)) continue
    const sourceRef = evidence.source_ref.trim()
    if (rows.some((row) => row.source_ref === sourceRef)) continue
    const sourceType = String(evidence.source_type || '').trim()
    const identity = `${sourceType.toLowerCase()}|${sourceRef}`
    if (seen.has(identity)) continue
    seen.add(identity)
    rows.push({ ...evidence, source_ref: sourceRef })
  }
  return rows.slice(0, 8)
}

/** 规则执行器已保存的受控子结论；用于解释多条件规则，不在浏览器重算质控结论。 */
export interface SingleRecordQcCriterionResult {
  criterion_id: string
  kind: 'text_length' | 'semantic_relation' | string
  status: 'passed' | 'failed' | 'unknown' | string
  reason_code: string
  actual_value?: number | string | boolean | null
  expected_value?: number | string | boolean | null
  operator?: string
  unit?: string
  rationale_code?: string
  dimensions?: string[]
  medical_analysis?: string
}

/** 数据不足结果保存的来源/字段缺口；仅用于展示后端已判定的受控事实。 */
export interface SingleRecordQcDataGapDetails {
  reason_code?: string
  missing_sources?: string[]
  missing_fields?: string[]
  required_sources?: string[]
  unavailable_sources?: string[]
  availability?: Record<string, string | boolean | null | undefined>
}

export function displayQcRuleName(ruleName: string, ruleId: string): string {
  const name = typeof ruleName === 'string' ? ruleName.trim() : ''
  const id = typeof ruleId === 'string' ? ruleId.trim().toUpperCase() : ''
  const shortId = id.replace(/^[A-Z]+\d+-(?=\d)/, '')
  return name && name.toUpperCase() !== id && name !== shortId ? name : '未命名质控点'
}

/**
 * 单病历最新结果接口的前端固定读模型。
 * 不承载任务树、前端去重或跨病历选择职责。
 */
export interface SingleRecordQcResultItem {
  /** 后端保存的规则和条目结构版本，不是临床日期。 */
  rule_version?: string
  schema_version?: string
  /** 保存结果的资料缺口描述，不代表当次源表读取快照。 */
  source_status?: string
  missing_fields?: string[]
  missing_sources?: string[]
  rule_id: string
  rule_name: string
  /** 规则总表提供的客户展示分组，不参与结果判定。 */
  source_document?: string
  /** 规则总表提供的客户质控点说明，不参与结果判定。 */
  qc_point?: string
  status: SingleRecordQcStatus
  display_status?: string
  reason_code?: string
  /** 统一七态业务投影（向后兼容可选字段） */
  business_status_code?: SevenStateCode | null
  business_status?: SevenStateKey | string | null
  business_status_label?: string | null
  business_reason_summary?: string | null
  business_dimension?: 'clinical' | 'system_material' | string | null
  data_gap_subcode?: string | null
  /** 跨规则同事件防重扣可选字段 */
  dedup_group_key?: string
  linked_primary_rule_id?: string
  is_deduction_counted?: boolean
  linked_defect_note?: string
  event_key?: string
  dedup_event_key?: string
  event_ref?: string
  exam_id?: string
  lab_id?: string
  critical_value_id?: string
  independent_defect?: boolean
  actual_defect_key?: string
  defect_key?: string
  defect_type?: string
  deduction_suppressed?: boolean
  suppression_note?: string
  conclusion?: string
  detail?: string
  actual?: string
  standard?: string
  suggestion?: string
  model_analysis?: string
  evidence?: SingleRecordQcEvidence[]
  criterion_results?: SingleRecordQcCriterionResult[]
  customer_display_facts?: Record<string, unknown>
  data_gap_details?: SingleRecordQcDataGapDetails
  /** 不适用判定的审计回执是否随结果保存；旧任务未保留时只标注，不回填、不改结论。 */
  audit_evidence_status?: 'retained' | 'not_retained'
  /** 后端固定说明文案（如“审计依据当时未保留”），前端原样展示。 */
  audit_evidence_message?: string
}

/**
 * 单病历最新已保存结果接口的固定返回结构。
 * 前端不再承担任务挑选、合并或去重职责。
 */
export interface SingleRecordQcResultPayload {
  schema_version: 'lx0609-single-record-result-v1'
  state: 'ready' | 'not_found' | 'technical_error'
  reason_code: string
  failure_stage?: QcMaterialFailureStage
  record_ref: string
  job_id: string
  result_view?: 'latest' | 'previous_valid'
  completed_at?: string | null
  read_only?: boolean
  rule_set_key?: string
  rule_set_version?: string
  items: SingleRecordQcResultItem[]
  expected_rule_count: number
  result_rule_count: number
  is_complete: boolean
  missing_rule_ids?: string[]
  conflicting_rule_ids?: string[]
  /** 任务执行范围及失败提示，不参与临床结论计数。 */
  result_scope?: 'full' | 'targeted' | 'unknown'
  execution_status?: 'partial_failed' | 'failed' | 'completed'
  execution_rule_count?: number
  executable_result_count?: number
  paused_placeholder_count?: number
  completed_rule_count?: number
  failed_rule_count?: number
  failed_rule_ids?: string[]
  /** 后端权威评分与评级保护摘要（存在时前端必须以此为准，绝不被本地重算覆盖） */
  score?: number | null
  grade?: string | null
  grade_withheld?: boolean | null
  grade_withheld_reasons?: string[] | null
  grade_display?: string | null
  score_display?: string | null
  evaluable_coverage?: number | null
  evaluable_coverage_pct?: number | null
  evaluable_numerator?: number | null
  evaluable_denominator?: number | null
  formal_included_count?: number | null
  missing_result_count?: number | null
  missing_result_rule_ids?: string[] | null
  evaluation_scope_status?: string | null
  coverage_summary?: string | null
  seven_state_counts?: Partial<Record<SevenStateCode, number>> | null
  critical_rule_config_status?: string | null
  critical_rule_config_gap?: string | null
  unevaluated_critical_rule_ids?: string[] | null
  suppressed_deductions?: AuthoritativeSuppressedDeduction[] | null
  dedup_links?: Record<string, AuthoritativeSuppressedDeduction> | null
  dedup_evidence_notes?: Record<string, AuthoritativeDedupEvidenceNote> | null
}

/** 只传服务端的任务计数。展示过滤会改变 items 数量，不能据此反推规则执行进度。 */
export function singleRecordExecutionCounts(payload: SingleRecordQcResultPayload) {
  const count = (value?: number) =>
    typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : null
  const failed = count(payload.failed_rule_count)
  return {
    incomplete: payload.is_complete === false || (failed ?? 0) > 0 ||
      payload.execution_status === 'partial_failed' || payload.execution_status === 'failed',
    enabled: count(payload.execution_rule_count),
    returned: count(payload.executable_result_count),
    paused: count(payload.paused_placeholder_count),
    expected: count(payload.expected_rule_count),
    saved: count(payload.completed_rule_count) ?? count(payload.result_rule_count),
    failed,
  }
}

export type SingleRecordExecutionCounts = ReturnType<typeof singleRecordExecutionCounts>

export function formatSingleRecordExecutionCounts(counts: SingleRecordExecutionCounts): string {
  const parts: string[] = []
  if (counts.returned !== null && counts.enabled !== null) {
    parts.push(`正式启用 ${counts.returned}/${counts.enabled} 项`)
  } else if (counts.returned !== null) {
    parts.push(`已返回 ${counts.returned} 个规则项`)
  } else if (counts.saved !== null) {
    // 历史快照只记录保存数（含暂停占位），不能称为已执行。
    const total = counts.expected !== null ? `/${counts.expected}` : ''
    parts.push(`已保存 ${counts.saved}${total} 项`)
  }
  if (counts.failed !== null && counts.failed > 0) parts.push(`未完成 ${counts.failed} 项`)
  else if (counts.incomplete) parts.push('结果不完整')
  if (counts.paused !== null && counts.paused > 0) parts.push(`暂停占位 ${counts.paused} 项`)
  return parts.join(' · ') || '未返回执行统计'
}

export interface PreviousResultRequest {
  resultView: 'previous_valid'
  anchorJobId?: string
}

/** 已核实的本轮零项失败可以作为时间锚点。403 时只能发起独立的授权查询。 */
export function previousResultRequest(response: {
  success: boolean
  status?: number
  data?: SingleRecordQcResultPayload
}): PreviousResultRequest | undefined {
  if (!response.success && response.status === 403) return { resultView: 'previous_valid' }
  const data = response.data
  if (
    response.success &&
    data?.state === 'technical_error' &&
    (data.failure_stage === 'material_capture' || data.failure_stage === 'material_preparation') &&
    data.job_id &&
    data.result_rule_count === 0 &&
    Array.isArray(data.items) &&
    data.items.length === 0
  ) {
    return { resultView: 'previous_valid', anchorJobId: data.job_id }
  }
}

export const MATERIAL_PREPARATION_FAILED_LABEL = '病历资料准备失败'
export const CAPTURE_FAILED_NOTICE = `最近一次${MATERIAL_PREPARATION_FAILED_LABEL}，未生成质控结果。`

export type SingleRecordQcResultTone = 'danger' | 'warning' | 'success' | 'neutral'

export interface SingleRecordQcResultViewItem extends SingleRecordQcResultItem {
  key: string
  displayStatus: string
  businessStatusCode: SevenStateCode | null
  businessStatus: SevenStateKey
  businessStatusLabel: string
  businessReasonSummary: string
  dedupNote: string
  dedupEvidenceStatus?: string
  dedupEvidenceNote?: string
  tone: SingleRecordQcResultTone
  sortOrder: number
  conclusionText: string
}

export interface SingleRecordQcStatusSummary {
  key: string
  label: string
  count: number
  tone: SingleRecordQcResultTone
}

/**
 * 单病历结果面板的唯一状态分组。它只负责展示归类，不能改变服务端 RuleDecision。
 * “待处理”统一承接需要人工关注、资料补充或技术排查的保守状态。
 */
export type SingleRecordQcResultTabKey =
  | 'all'
  | 'non_compliant'
  | 'pending'
  | 'not_applicable'
  | 'compliant'

export interface SingleRecordQcStatusTab {
  key: SingleRecordQcResultTabKey
  label: string
  count: number
}

export type SingleRecordQcResultReportTab =
  | 'non_compliant'
  | 'data_gap'
  | 'uncertain'
  | 'evaluation_pending'
  | 'technical_error'
  | 'compliant'
  | 'not_applicable'
  | 'all'

export interface SingleRecordQcResultDocumentGroup {
  key: string
  sourceDocument: string
  items: SingleRecordQcResultViewItem[]
}

export interface SingleRecordQcResultPresentation {
  counts: {
    nonCompliant: number
    dataGap: number
    uncertain: number
    evaluationPending: number
    notApplicable: number
    compliant: number
    technicalError: number
    other: number
  }
  sectionsByTab: Record<SingleRecordQcResultReportTab, SingleRecordQcResultDocumentGroup[]>
}

const STATUS_PRESENTATION: Record<
  string,
  { label: string; tone: SingleRecordQcResultTone; sortOrder: number }
> = {
  non_compliant: { label: QC_RESULT_STATUS_LABELS.non_compliant, tone: 'danger', sortOrder: 10 },
  ai_suggested_non_compliant: { label: '建议复核', tone: 'warning', sortOrder: 20 },
  technical_error: {
    label: QC_RESULT_STATUS_LABELS.technical_error,
    tone: 'warning',
    sortOrder: 30,
  },
  evaluation_unknown: { label: '待确认', tone: 'warning', sortOrder: 40 },
  uncertain: { label: QC_RESULT_STATUS_LABELS.uncertain, tone: 'warning', sortOrder: 40 },
  data_gap: { label: QC_RESULT_STATUS_LABELS.data_gap, tone: 'warning', sortOrder: 50 },
  not_executed: { label: '未执行', tone: 'warning', sortOrder: 60 },
  not_applicable: { label: '不适用', tone: 'neutral', sortOrder: 70 },
  compliant: { label: '合规', tone: 'success', sortOrder: 80 },
  ai_suggested_compliant: { label: '建议复核', tone: 'warning', sortOrder: 90 },
}

function text(value: unknown): string {
  return String(value || '').trim()
}

export type ConsultationRecommendationState =
  | 'specific'
  | 'generic'
  | 'missing'
  | 'unknown'
  | 'partial'
  | 'excluded'

export interface ConsultationRecommendationRow {
  key: string
  episodeIndex: number
  recommendationIndex?: number
  /** 会诊记录时间：医嘱核对窗口的终点（当天结束） */
  opinionTime?: string
  /** 医嘱核对窗口的起点（会诊记录前3天） */
  windowStartDate?: string
  /** 会诊记录写明患者/家属拒绝或暂缓、因而不核对的措施 */
  declinedMeasures?: string[]
  text: string
  state: ConsultationRecommendationState
  statusLabel: string
  detail: string
}

export interface ConsultationRecommendationPresentation {
  comparedCount: number
  excludedCount: number
  rows: ConsultationRecommendationRow[]
  checkedSources: string[]
}

// 用户口径（2026-10-20）：023 只认会诊记录前3天至会诊记录当天开立的住院医嘱，不看病程；
// 系统无可靠会诊日期，固定回看3天。
const CONSULTATION_EXECUTION_STATE_PRESENTATION: Record<
  Exclude<ConsultationRecommendationState, 'excluded' | 'partial'>,
  { statusLabel: string; detail: string }
> = {
  specific: {
    statusLabel: '已执行',
    detail: '会诊记录前3天至当天已开立对应医嘱',
  },
  generic: {
    statusLabel: '执行医嘱不具体',
    detail: '会诊记录前3天至当天仅有与建议笼统相关的医嘱，不能确认具体落实',
  },
  missing: {
    statusLabel: '未执行',
    detail: '会诊记录前3天至当天未开立与建议对应的医嘱',
  },
  unknown: {
    statusLabel: '资料待核实',
    detail: '本条建议的执行情况尚未形成可靠结论',
  },
}

const CONSULTATION_EXECUTION_SOURCES = [
  '会诊记录前3天至当天开立的住院药品医嘱',
  '会诊记录前3天至当天开立的住院非药品医嘱（“继续/维持”原治疗的建议也认此前已开立的医嘱）',
]

const CONSULTATION_EXCLUSION_DETAILS: Record<string, string> = {
  execution_condition_not_defined: '建议未说明何时达到执行条件，不能据未找到记录判定未落实',
  non_order_recommendation: '卧床、体位、饮食营养、护理宣教等建议不通过开立医嘱落实，不核对',
  home_medication: '院外自带药建议不核对',
  condition_not_met: '条件式建议在核对期间未开立对应医嘱，视为条件未成立，不核对',
  declined_in_record: '会诊记录写明患者或家属拒绝、或暂缓执行，不核对',
}

function dateOnly(value: unknown): string {
  const raw = text(value)
  return /^\d{4}-\d{2}-\d{2}$/.test(raw) ? raw : ''
}

function recordTime(value: unknown): string {
  const raw = text(value)
  const matched = raw.match(/^(\d{4}-\d{2}-\d{2})(?: (\d{2}:\d{2}):\d{2})?$/)
  if (!matched) return ''
  return matched[2] ? `${matched[1]} ${matched[2]}` : matched[1]
}

function measureList(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  return value
    .map((item) => text(item))
    .filter(Boolean)
    .slice(0, 8)
}

function positiveInteger(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : null
}

export function buildConsultationRecommendationPresentation(
  item: Pick<SingleRecordQcResultItem, 'rule_id' | 'customer_display_facts'>,
): ConsultationRecommendationPresentation | null {
  if (text(item.rule_id).toUpperCase() !== 'LX0609-03-01-04') return null
  const facts = item.customer_display_facts
  if (!facts || typeof facts !== 'object' || Array.isArray(facts)) return null

  const rows: ConsultationRecommendationRow[] = []
  const evidence = (facts as Record<string, unknown>).recommendation_evidence
  if (Array.isArray(evidence)) {
    for (const entry of evidence) {
      if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue
      const record = entry as Record<string, unknown>
      const episodeIndex = positiveInteger(record.episode_index)
      const recommendationIndex = positiveInteger(record.recommendation_index)
      const recommendationText = text(record.recommendation_text)
      const state = text(record.execution_state) as Exclude<
        ConsultationRecommendationState,
        'excluded'
      >
      const statePresentation = CONSULTATION_EXECUTION_STATE_PRESENTATION[state]
      if (!episodeIndex || !recommendationIndex || !recommendationText || !statePresentation)
        continue
      const opinionTime = recordTime(record.opinion_time)
      const windowStartDate = dateOnly(record.window_start_date)
      const missingMeasures = measureList(record.missing_measures)
      const declinedMeasures = measureList(record.declined_measures)
      const partial = state === 'specific' && missingMeasures.length > 0
      const presentation = partial
        ? {
            state: 'partial' as const,
            statusLabel: '部分措施未执行',
            detail: `会诊记录前3天至当天未开立以下措施的医嘱：${missingMeasures.join('、')}`,
          }
        : { state, ...statePresentation }
      rows.push({
        key: `compared-${episodeIndex}-${recommendationIndex}`,
        episodeIndex,
        recommendationIndex,
        ...(opinionTime ? { opinionTime } : {}),
        ...(windowStartDate ? { windowStartDate } : {}),
        ...(declinedMeasures.length ? { declinedMeasures } : {}),
        text: recommendationText,
        ...presentation,
        detail: declinedMeasures.length
          ? `${presentation.detail}；会诊记录写明不执行：${declinedMeasures.join('、')}，该项不核对`
          : presentation.detail,
      })
    }
  }

  const comparedCount = rows.length
  const excluded = (facts as Record<string, unknown>).excluded_recommendations
  if (Array.isArray(excluded)) {
    for (const [index, entry] of excluded.entries()) {
      if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue
      const record = entry as Record<string, unknown>
      const episodeIndex = positiveInteger(record.episode_index)
      const recommendationText = text(record.recommendation_text)
      const detail = CONSULTATION_EXCLUSION_DETAILS[text(record.exclusion_reason)]
      if (!episodeIndex || !recommendationText || !detail) continue
      rows.push({
        key: `excluded-${episodeIndex}-${index}`,
        episodeIndex,
        text: recommendationText,
        state: 'excluded',
        statusLabel: '未纳入核对',
        detail,
      })
    }
  }

  if (!rows.length) return null
  return {
    comparedCount,
    excludedCount: rows.length - comparedCount,
    rows,
    checkedSources: [...CONSULTATION_EXECUTION_SOURCES],
  }
}

export function toSingleRecordQcResultViewItem(
  item: SingleRecordQcResultItem,
  index: number,
  allItems: readonly SingleRecordQcResultItem[] = [],
  authoritativeDedup?: AuthoritativeDedupContext | null,
): SingleRecordQcResultViewItem {
  const seven = projectSevenState(item)
  const presentation = STATUS_PRESENTATION[item.status] || {
    label: seven.label,
    tone: (seven.tone === 'info' ? 'warning' : seven.tone) as SingleRecordQcResultTone,
    sortOrder: 45,
  }
  const sevenTone: SingleRecordQcResultTone =
    seven.code === 'S02' || seven.code === 'S07'
      ? 'danger'
      : seven.code === 'S01'
        ? 'success'
        : seven.code === 'S03'
          ? 'neutral'
          : 'warning'
  const dedupDecision = resolveDedupDecision(item, allItems, authoritativeDedup)
  const dedupNote = dedupDecision.suppressed ? dedupDecision.suppressionNote : ''
  const dedupEvidenceNote = !dedupDecision.suppressed ? dedupDecision.dedupEvidenceNote : ''
  const preferredBadge =
    seven.code === 'S04' || seven.code === 'S05' || seven.code === 'S06' || seven.code === 'S07'
      ? seven.reasonSummary
      : /\p{Script=Han}/u.test(text(item.display_status))
        ? text(item.display_status)
        : seven.label || presentation.label
  return {
    ...item,
    evidence: Array.isArray(item.evidence) ? item.evidence : [],
    key: `${text(item.rule_id) || 'unknown-rule'}-${index}`,
    displayStatus: preferredBadge,
    businessStatusCode: seven.code,
    businessStatus: seven.key,
    businessStatusLabel: seven.label,
    businessReasonSummary: seven.reasonSummary,
    dedupNote,
    dedupEvidenceStatus: dedupDecision.dedupEvidenceStatus,
    dedupEvidenceNote,
    tone: seven.code ? sevenTone : presentation.tone,
    sortOrder: presentation.sortOrder,
    conclusionText: text(item.conclusion),
  }
}

export function buildSingleRecordQcResultItems(
  items: SingleRecordQcResultItem[] | undefined | null,
  authoritativeDedup?: AuthoritativeDedupContext | null,
): SingleRecordQcResultViewItem[] {
  const list = items || []
  return list.map((item, index) =>
    toSingleRecordQcResultViewItem(item, index, list, authoritativeDedup),
  )
}

function resolveSingleRecordQcReportTab(
  item: Pick<SingleRecordQcResultViewItem, 'status' | 'businessStatusCode'>,
): Exclude<SingleRecordQcResultReportTab, 'all'> | null {
  if (item.businessStatusCode === 'S02') return 'non_compliant'
  if (item.businessStatusCode === 'S04') return 'data_gap'
  if (item.businessStatusCode === 'S05') return 'uncertain'
  if (item.businessStatusCode === 'S06') return 'evaluation_pending'
  if (item.businessStatusCode === 'S07') return 'technical_error'
  if (item.businessStatusCode === 'S01') return 'compliant'
  if (item.businessStatusCode === 'S03') return 'not_applicable'
  if (item.status === 'non_compliant') return 'non_compliant'
  if (item.status === 'data_gap') return 'data_gap'
  if (item.status === 'uncertain' || item.status === 'evaluation_unknown' || isAiSuggestion(item.status))
    return 'uncertain'
  if (item.status === 'technical_error') return 'technical_error'
  if (item.status === 'compliant') return 'compliant'
  if (item.status === 'not_applicable') return 'not_applicable'
  return null
}

function groupSingleRecordQcResultItems(
  items: SingleRecordQcResultViewItem[],
): SingleRecordQcResultDocumentGroup[] {
  const groups = new Map<string, SingleRecordQcResultDocumentGroup>()
  items.forEach((item) => {
    const sourceDocument = text(item.source_document) || '其他质控点'
    const existing = groups.get(sourceDocument)
    if (existing) {
      existing.items.push(item)
      return
    }
    groups.set(sourceDocument, {
      key: sourceDocument,
      sourceDocument,
      items: [item],
    })
  })
  return Array.from(groups.values())
}

/**
 * 只把 Canonical 条目组织成客户可扫描的报告结构，不修改状态、顺序或结论。
 */
export function buildSingleRecordQcPresentation(
  items: SingleRecordQcResultItem[] | undefined | null,
  authoritativeDedup?: AuthoritativeDedupContext | null,
): SingleRecordQcResultPresentation {
  const sourceItems = items || []
  const ruleIds = new Set<string>()
  sourceItems.forEach((item) => {
    const ruleId = text(item.rule_id).toUpperCase()
    if (!ruleId) {
      throw new Error('单病历质控结果缺少规则身份')
    }
    if (ruleIds.has(ruleId)) {
      throw new Error(`单病历质控结果存在重复规则：${ruleId}`)
    }
    ruleIds.add(ruleId)
  })

  const viewItems = buildSingleRecordQcResultItems(sourceItems, authoritativeDedup)
  const nonCompliantItems = viewItems.filter(
    (item) => resolveSingleRecordQcReportTab(item) === 'non_compliant',
  )
  const dataGapItems = viewItems.filter(
    (item) => resolveSingleRecordQcReportTab(item) === 'data_gap',
  )
  const uncertainItems = viewItems.filter(
    (item) => resolveSingleRecordQcReportTab(item) === 'uncertain',
  )
  const evaluationPendingItems = viewItems.filter(
    (item) => resolveSingleRecordQcReportTab(item) === 'evaluation_pending',
  )
  const technicalErrorItems = viewItems.filter(
    (item) => resolveSingleRecordQcReportTab(item) === 'technical_error',
  )
  const compliantItems = viewItems.filter(
    (item) => resolveSingleRecordQcReportTab(item) === 'compliant',
  )
  const notApplicableItems = viewItems.filter(
    (item) => resolveSingleRecordQcReportTab(item) === 'not_applicable',
  )

  return {
    counts: {
      nonCompliant: nonCompliantItems.length,
      dataGap: dataGapItems.length,
      uncertain: uncertainItems.length,
      evaluationPending: evaluationPendingItems.length,
      notApplicable: notApplicableItems.length,
      compliant: compliantItems.length,
      technicalError: technicalErrorItems.length,
      other:
        viewItems.length -
        nonCompliantItems.length -
        dataGapItems.length -
        uncertainItems.length -
        evaluationPendingItems.length -
        compliantItems.length -
        notApplicableItems.length -
        technicalErrorItems.length,
    },
    sectionsByTab: {
      non_compliant: groupSingleRecordQcResultItems(nonCompliantItems),
      data_gap: groupSingleRecordQcResultItems(dataGapItems),
      uncertain: groupSingleRecordQcResultItems(uncertainItems),
      evaluation_pending: groupSingleRecordQcResultItems(evaluationPendingItems),
      technical_error: groupSingleRecordQcResultItems(technicalErrorItems),
      compliant: groupSingleRecordQcResultItems(compliantItems),
      not_applicable: groupSingleRecordQcResultItems(notApplicableItems),
      all: groupSingleRecordQcResultItems(viewItems),
    },
  }
}

export function buildSingleRecordQcStatusSummary(
  items: SingleRecordQcResultViewItem[],
): SingleRecordQcStatusSummary[] {
  const order: Array<{ key: string; label: string; tone: SingleRecordQcResultTone }> = [
    { key: 'danger', label: '确定问题', tone: 'danger' },
    { key: 'warning', label: '待处理', tone: 'warning' },
    { key: 'neutral', label: '不适用', tone: 'neutral' },
    { key: 'success', label: '合规', tone: 'success' },
  ]
  return order
    .map((item) => ({
      ...item,
      count: items.filter((result) => result.tone === item.tone).length,
    }))
    .filter((item) => item.count > 0)
}

export function resolveSingleRecordQcResultTab(
  item: Pick<SingleRecordQcResultViewItem, 'status' | 'reason_code'>,
): SingleRecordQcResultTabKey {
  // 暂停项只在“全部”中保留；技术失败和其他未执行项仍需处理。
  if (item.status === 'not_executed' && item.reason_code === 'policy_definition_pending') return 'all'
  if (item.status === 'non_compliant') return 'non_compliant'
  if (item.status === 'not_applicable') return 'not_applicable'
  if (item.status === 'compliant') return 'compliant'
  return 'pending'
}

export function buildSingleRecordQcStatusTabs(
  items: SingleRecordQcResultViewItem[],
): SingleRecordQcStatusTab[] {
  return [
    {
      key: 'non_compliant',
      label: '确定问题',
      count: items.filter((item) => resolveSingleRecordQcResultTab(item) === 'non_compliant')
        .length,
    },
    {
      key: 'pending',
      label: '待处理',
      count: items.filter((item) => resolveSingleRecordQcResultTab(item) === 'pending').length,
    },
    {
      key: 'not_applicable',
      label: '不适用',
      count: items.filter((item) => resolveSingleRecordQcResultTab(item) === 'not_applicable')
        .length,
    },
    {
      key: 'compliant',
      label: '合规',
      count: items.filter((item) => resolveSingleRecordQcResultTab(item) === 'compliant').length,
    },
    {
      key: 'all',
      label: '全部',
      count: items.length,
    },
  ]
}

export type DischargeCourseCheckState = 'missing' | 'uncertain' | 'present'

export interface DischargeCourseCheckRow {
  key: string
  documentIndex: number
  multiDoc: boolean
  field: 'treatment' | 'evolution' | 'outcome'
  label: string
  state: DischargeCourseCheckState
  statusLabel: string
  basis: string
  excerpt: string
}

export interface DischargeCourseEventRow {
  key: string
  sourceLabel: string
  state: DischargeCourseCheckState
  statusLabel: string
  excerpt: string
}

export interface DischargeCoursePresentation {
  checkRows: DischargeCourseCheckRow[]
  eventRows: DischargeCourseEventRow[]
  missingCount: number
  uncertainCount: number
  presentCount: number
  omittedEventCount: number
  totalEvents: number
}

const DISCHARGE_COURSE_FIELD_LABELS: Record<DischargeCourseCheckRow['field'], string> = {
  treatment: '具体诊疗措施',
  evolution: '病情演变',
  outcome: '疗效及转归',
}

const DISCHARGE_COURSE_FIELD_ORDER: Record<string, number> = {
  treatment: 0,
  evolution: 1,
  outcome: 2,
}

const DISCHARGE_COURSE_STATE_ORDER: Record<DischargeCourseCheckState, number> = {
  missing: 0,
  uncertain: 1,
  present: 2,
}

const DISCHARGE_COURSE_EVENT_SOURCE_LABELS: Record<string, string> = {
  surgery_record: '手术记录',
  pathology_exam_report: '病理报告',
  bloodtrans_record: '输血记录',
  rescue_record: '抢救记录',
  inpat_nondrug_order: '转科医嘱',
  transfer_out_record: '转出记录',
  transfer_in_record: '转入记录',
  crisis_value_record: '危急值记录',
}

function normalizeDischargeCourseState(value: unknown): DischargeCourseCheckState | null {
  const raw = text(value)
  if (raw === 'missing' || raw === 'uncertain' || raw === 'present') return raw
  return null
}

export function buildDischargeCoursePresentation(
  item: Pick<SingleRecordQcResultItem, 'rule_id' | 'customer_display_facts'>,
): DischargeCoursePresentation | null {
  if (text(item.rule_id).toUpperCase() !== 'LX0609-08-01-05') return null
  const facts = item.customer_display_facts
  if (!facts || typeof facts !== 'object' || Array.isArray(facts)) return null
  const record = facts as Record<string, unknown>
  if (text(record.verification_kind) !== 'discharge_course_content') return null

  const rawChecks = Array.isArray(record.checks) ? record.checks : []
  const rawDocs = Array.isArray(record.documents) ? record.documents : []
  const rawEvents = Array.isArray(record.events) ? record.events : []

  const docSources = new Map<number, string>()
  for (const entry of rawDocs) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue
    const doc = entry as Record<string, unknown>
    const idx = positiveInteger(doc.document_index)
    const src = text(doc.source)
    if (idx && src) docSources.set(idx, src)
  }

  const dischargeDocIndices = new Set<number>()
  for (const entry of rawChecks) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue
    const idx = positiveInteger((entry as Record<string, unknown>).document_index)
    if (idx) dischargeDocIndices.add(idx)
  }
  const multiDoc = dischargeDocIndices.size > 1

  const checkRows: DischargeCourseCheckRow[] = []
  for (const entry of rawChecks) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue
    const c = entry as Record<string, unknown>
    const idx = positiveInteger(c.document_index)
    const fieldRaw = text(c.field)
    if (fieldRaw !== 'treatment' && fieldRaw !== 'evolution' && fieldRaw !== 'outcome') continue
    const state = normalizeDischargeCourseState(c.state)
    if (!idx || !state) continue
    const basis =
      text(c.basis) ||
      (state === 'missing'
        ? '出院记录未见明确描述'
        : state === 'uncertain'
          ? '存在表述冲突，需人工复核'
          : '')
    checkRows.push({
      key: `check-${idx}-${fieldRaw}`,
      documentIndex: idx,
      multiDoc,
      field: fieldRaw,
      label: DISCHARGE_COURSE_FIELD_LABELS[fieldRaw],
      state,
      statusLabel: state === 'missing' ? '缺失' : state === 'uncertain' ? '待复核' : '已记录',
      basis,
      excerpt: state === 'present' ? text(c.excerpt) : '',
    })
  }

  checkRows.sort(
    (a, b) =>
      DISCHARGE_COURSE_STATE_ORDER[a.state] - DISCHARGE_COURSE_STATE_ORDER[b.state] ||
      a.documentIndex - b.documentIndex ||
      (DISCHARGE_COURSE_FIELD_ORDER[a.field] ?? 9) - (DISCHARGE_COURSE_FIELD_ORDER[b.field] ?? 9),
  )

  const eventRows: DischargeCourseEventRow[] = []
  for (const [index, entry] of rawEvents.entries()) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue
    const ev = entry as Record<string, unknown>
    const docIdx = positiveInteger(ev.document_index)
    const matches = Array.isArray(ev.matches) ? ev.matches : []
    const states = matches
      .map((m) =>
        m && typeof m === 'object' && !Array.isArray(m)
          ? normalizeDischargeCourseState((m as Record<string, unknown>).state)
          : null,
      )
      .filter((s): s is DischargeCourseCheckState => s !== null)
    const state: DischargeCourseCheckState = states.includes('missing')
      ? 'missing'
      : states.includes('uncertain')
        ? 'uncertain'
        : 'present'
    const sourceKey = docIdx ? docSources.get(docIdx) || '' : ''
    eventRows.push({
      key: `event-${index}-${docIdx ?? 0}`,
      sourceLabel: DISCHARGE_COURSE_EVENT_SOURCE_LABELS[sourceKey] || '重要住院事件',
      state,
      statusLabel: state === 'missing' ? '未提及' : state === 'uncertain' ? '待复核' : '已提及',
      excerpt: text(ev.excerpt),
    })
  }

  eventRows.sort(
    (a, b) => DISCHARGE_COURSE_STATE_ORDER[a.state] - DISCHARGE_COURSE_STATE_ORDER[b.state],
  )

  if (!checkRows.length && !eventRows.length) return null

  return {
    checkRows,
    eventRows,
    missingCount: checkRows.filter((row) => row.state === 'missing').length,
    uncertainCount: checkRows.filter((row) => row.state === 'uncertain').length,
    presentCount: checkRows.filter((row) => row.state === 'present').length,
    omittedEventCount: eventRows.filter((row) => row.state === 'missing').length,
    totalEvents: eventRows.length,
  }
}
