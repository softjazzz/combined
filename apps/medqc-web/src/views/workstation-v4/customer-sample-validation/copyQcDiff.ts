import { displayQcRuleName } from './single-record-result-model'
import { QC_RESULT_STATUS_LABELS } from '../utils/qcResultStatusLabels'

export type CopyQcDiffDirection = 'newly_failed' | 'newly_passed' | 'scope_changed'
export type CopyQcDiffStatusTone = 'danger' | 'warning' | 'success' | 'neutral'
export type CopyDiffReceiptOpType = 'delete' | 'update' | 'insert' | string

export interface QcDiffRuleResultLike {
  rule_id?: string | null
  qc_point_id?: string | null
  rule_name?: string | null
  qc_point_name?: string | null
  qc_point?: string | null
  status?: string | null
  display_status?: string | null
  reason_code?: string | null
  conclusion?: string | null
  findings?: string | null
  detail?: string | null
  actual?: string | null
  source_document?: string | null
}

export interface CopyDiffReceiptEntry {
  op: CopyDiffReceiptOpType
  table: string
  affected_rows?: number | null
  source_document_id?: string | null
  target_document_id?: string | null
  document_title?: string | null
  title?: string | null
  patched_fields?: string[] | null
  patch?: Record<string, unknown> | null
  row?: Record<string, unknown> | null
}

export interface CopyDiffContext {
  cloneMode?: 'deep_clone_diff' | 'legacy_flat' | string
  sourceRecordLabel?: string
  sourceVisitId?: string
  tablesCopiedCount?: number | null
  rowsCopiedCount?: number | null
  diffReceipt?: CopyDiffReceiptEntry[] | null
  sourceResults?: QcDiffRuleResultLike[] | null
  /** Optional explicit copy results; inside QCRecordResultComparisonDrawer defaults to latestResult.items. */
  copyResults?: QcDiffRuleResultLike[] | null
  sourceBaselineLoading?: boolean
  sourceBaselineError?: string | null
}

export interface FlippedQcRuleItem {
  ruleId: string
  ruleName: string
  sourceDocument: string
  beforeStatus: string
  afterStatus: string
  beforeStatusLabel: string
  afterStatusLabel: string
  beforeTone: CopyQcDiffStatusTone
  afterTone: CopyQcDiffStatusTone
  beforeReason: string
  afterReason: string
  direction: CopyQcDiffDirection
  directionLabel: string
}

export interface DiffReceiptSummaryItem {
  key: string
  op: 'delete' | 'update' | 'insert' | 'other'
  rawOp: string
  opLabel: string
  table: string
  tableLabel: string
  documentTitle: string
  patchedFields: string[]
  patchedFieldLabels: string[]
  affectedRows: number | null
  summaryText: string
}

export interface DiffReceiptSummary {
  items: DiffReceiptSummaryItem[]
  totalOps: number
  deleteCount: number
  updateCount: number
  insertCount: number
}

export interface CopyQcDiffResult {
  flippedRules: FlippedQcRuleItem[]
  unchangedCount: number
  totalCompared: number
  uncomparedCount: number
  uncomparedSourceOnlyCount: number
  uncomparedCopyOnlyCount: number
  newlyFailedCount: number
  newlyPassedCount: number
  scopeChangedCount: number
  diffReceiptSummary: DiffReceiptSummary
}

const CDM_TABLE_LABELS: Record<string, string> = {
  mr: '病案首页',
  diagnosis: '诊断信息',
  mr_surgery: '病案首页手术',
  mr_cost: '病案首页费用',
  mr_bloodtrans: '输血首页摘要',
  admission_record: '入院记录',
  first_course_record: '首次病程记录',
  daily_course_record: '日常病程记录',
  senior_course_record: '上级医师查房记录',
  course_record: '病程记录',
  rescue_record: '抢救记录',
  summary_record: '阶段小结',
  consultation_record: '请会诊执行记录',
  diffcase_discussion_record: '疑难病例讨论记录',
  surgery_record: '手术记录',
  presurg_summary: '术前小结',
  presurg_discussion: '术前讨论记录',
  postsurg_firstcourse_record: '术后首次病程记录',
  surgery_safecheck_record: '手术安全核查记录单',
  surgery_application: '手术申请单',
  surgery_risk_assessment: '手术风险评估',
  surgery_inventory_record: '手术物品清点记录',
  anesthesia_record: '麻醉记录',
  preane_surveil_record: '麻醉术前访视记录',
  postane_surveil_record: '麻醉术后访视记录',
  anesthesia_consent: '麻醉知情同意书',
  anesthesia_consent_form: '麻醉知情同意书',
  surgery_inform_consent: '手术知情同意书',
  docpat_commu_record: '医患沟通记录',
  exam_report: '检查报告',
  exam_master: '检查主记录',
  exam_item_report: '检查项目报告',
  lab_report: '检验报告',
  labtest_master: '检验主记录',
  labtest_item_report: '检验项目明细',
  pathology_exam_report: '病理检查报告',
  pathology_exam_master: '病理检查申请单',
  crisis_value_record: '危急值记录',
  blood_application: '输血申请单',
  bloodtrans_record: '输血记录',
  blood_transfusion_record: '输血记录',
  transfusion_record: '输血记录',
  blood_transfusion_consent: '输血治疗同意书',
  transfusion_evaluation: '输血前后评价记录',
  medical_order: '医嘱',
  inpat_drug_order: '住院药品医嘱',
  inpat_nondrug_order: '住院非药物医嘱',
  inpat_bill_item: '住院费用明细',
  discharge_record: '出院记录',
  death_record: '死亡记录',
  death_discussion: '死亡病例讨论记录',
  transfer_in_record: '转入记录',
  transfer_out_record: '转出记录',
  handoff_record: '交班记录',
  handover_record: '接班记录',
  physician_handoff: '医师交接记录',
  physician_change_event: '医师变更记录',
  medical_insurance_settlement: '医保结算',
  medical_insurance_settlement_cost: '医保结算明细',
  nursing_record: '护理记录',
  vital_signs: '生命体征',
  discharge_prescription: '出院带药处方',
  outpat_prescription: '处方记录',
}

const PATCHED_FIELD_LABELS: Record<string, string> = {
  record_content: '正文内容',
  content: '正文内容',
  document_title: '文书标题',
  title: '文书标题',
  record_time: '记录时间',
  record_datetime: '记录时间',
  submit_time: '提交时间',
  submitter: '记录医师',
  doctor_name: '记录医师',
  order_start_time: '医嘱开始时间',
  order_stop_time: '医嘱停止时间',
}

const STATUS_META: Record<string, { label: string; tone: CopyQcDiffStatusTone }> = {
  non_compliant: { label: QC_RESULT_STATUS_LABELS.non_compliant, tone: 'danger' },
  ai_suggested_non_compliant: { label: '建议复核', tone: 'warning' },
  compliant: { label: '合规', tone: 'success' },
  ai_suggested_compliant: { label: '建议复核（合规）', tone: 'warning' },
  not_applicable: { label: '不适用', tone: 'neutral' },
  data_gap: { label: QC_RESULT_STATUS_LABELS.data_gap, tone: 'warning' },
  uncertain: { label: QC_RESULT_STATUS_LABELS.uncertain, tone: 'warning' },
  evaluation_unknown: { label: '待确认', tone: 'warning' },
  technical_error: { label: QC_RESULT_STATUS_LABELS.technical_error, tone: 'warning' },
  not_executed: { label: '未执行', tone: 'neutral' },
  missing: { label: '未纳入', tone: 'neutral' },
}

const DIRECTION_LABELS: Record<CopyQcDiffDirection, string> = {
  newly_failed: '新增问题',
  newly_passed: '转为合规',
  scope_changed: '状态变化',
}

const DIRECTION_ORDER: Record<CopyQcDiffDirection, number> = {
  newly_failed: 0,
  newly_passed: 1,
  scope_changed: 2,
}

function cleanText(value: unknown): string {
  return String(value ?? '').trim()
}

export function normalizeQcDiffStatus(status?: string | null): string {
  const normalized = cleanText(status).toLowerCase()
  return normalized || 'missing'
}

export function formatQcDiffStatusLabel(status?: string | null, displayStatus?: string | null): string {
  const normalized = normalizeQcDiffStatus(status)
  const mapped = STATUS_META[normalized]
  if (mapped) return mapped.label
  const explicit = cleanText(displayStatus)
  return explicit || normalized
}

export function getQcDiffStatusTone(status?: string | null): CopyQcDiffStatusTone {
  const normalized = normalizeQcDiffStatus(status)
  return STATUS_META[normalized]?.tone ?? 'neutral'
}

export function resolveCdmTableLabel(table?: string | null): string {
  const raw = cleanText(table)
  if (!raw) return '未知文书表'
  const lower = raw.toLowerCase()
  const withoutSchema = lower.includes('.') ? lower.split('.').pop() || lower : lower
  return CDM_TABLE_LABELS[withoutSchema] || raw
}

export function resolveDiffFieldLabel(fieldName?: string | null): string {
  const raw = cleanText(fieldName)
  if (!raw) return ''
  return PATCHED_FIELD_LABELS[raw.toLowerCase()] || raw
}

export function resolveDiffRuleId(item?: QcDiffRuleResultLike | null): string {
  if (!item) return ''
  return cleanText(item.rule_id || item.qc_point_id)
}

function resolveRuleName(
  primary?: QcDiffRuleResultLike | null,
  fallback?: QcDiffRuleResultLike | null,
  ruleId = '',
): string {
  const candidate =
    cleanText(primary?.rule_name) ||
    cleanText(primary?.qc_point_name) ||
    cleanText(fallback?.rule_name) ||
    cleanText(fallback?.qc_point_name) ||
    cleanText(primary?.qc_point) ||
    cleanText(fallback?.qc_point)
  if (!candidate) return ruleId || '未命名质控点'
  return displayQcRuleName(candidate, ruleId)
}

function resolveRuleReason(item?: QcDiffRuleResultLike | null): string {
  if (!item) return ''
  return (
    cleanText(item.conclusion) ||
    cleanText(item.findings) ||
    cleanText(item.detail) ||
    cleanText(item.actual) ||
    cleanText(item.reason_code)
  )
}

function isFailedStatus(status: string): boolean {
  return status === 'non_compliant' || status === 'ai_suggested_non_compliant'
}

function isPassedStatus(status: string): boolean {
  return status === 'compliant' || status === 'ai_suggested_compliant'
}

export function classifyQcDiffDirection(
  beforeStatus: string,
  afterStatus: string,
): CopyQcDiffDirection {
  const before = normalizeQcDiffStatus(beforeStatus)
  const after = normalizeQcDiffStatus(afterStatus)

  if (!isFailedStatus(before) && isFailedStatus(after)) {
    return 'newly_failed'
  }
  if (
    isPassedStatus(after) &&
    (isFailedStatus(before) ||
      before === 'data_gap' ||
      before === 'uncertain' ||
      before === 'evaluation_unknown')
  ) {
    return 'newly_passed'
  }
  return 'scope_changed'
}

export function summarizeDiffReceipt(
  diffReceipt?: ReadonlyArray<CopyDiffReceiptEntry> | null,
): DiffReceiptSummary {
  const entries = Array.isArray(diffReceipt) ? diffReceipt : []
  const items: DiffReceiptSummaryItem[] = []
  let deleteCount = 0
  let updateCount = 0
  let insertCount = 0

  entries.forEach((entry, index) => {
    if (!entry || typeof entry !== 'object') return
    const rawOp = cleanText(entry.op).toLowerCase()
    const op: DiffReceiptSummaryItem['op'] =
      rawOp === 'delete' || rawOp === 'update' || rawOp === 'insert' ? rawOp : 'other'

    let opLabel = rawOp || '变更文书'
    if (op === 'delete') {
      opLabel = '删除文书'
      deleteCount += 1
    } else if (op === 'update') {
      opLabel = '修改文书'
      updateCount += 1
    } else if (op === 'insert') {
      opLabel = '新增文书'
      insertCount += 1
    }

    const table = cleanText(entry.table)
    const tableLabel = resolveCdmTableLabel(table)

    const rowObj = entry.row && typeof entry.row === 'object' ? entry.row : null
    const patchObj = entry.patch && typeof entry.patch === 'object' ? entry.patch : null
    const documentTitle =
      cleanText(entry.document_title) ||
      cleanText(entry.title) ||
      cleanText(rowObj?.document_title) ||
      cleanText(rowObj?.title) ||
      cleanText(patchObj?.document_title) ||
      cleanText(patchObj?.title)

    const patchedFieldsSource: string[] = Array.isArray(entry.patched_fields)
      ? entry.patched_fields
      : patchObj
        ? Object.keys(patchObj)
        : []
    const patchedFields: string[] = patchedFieldsSource
      .map((field) => cleanText(field))
      .filter((field): field is string => field.length > 0)
    const patchedFieldLabels: string[] = Array.from(
      new Set<string>(
        patchedFields
          .map((field) => resolveDiffFieldLabel(field))
          .filter((label): label is string => label.length > 0),
      ),
    )

    const parsedRows =
      entry.affected_rows !== undefined &&
      entry.affected_rows !== null &&
      Number.isFinite(Number(entry.affected_rows))
        ? Number(entry.affected_rows)
        : null

    const titlePart = documentTitle ? `「${documentTitle}」` : ''
    const fieldPart =
      op === 'update' && patchedFieldLabels.length > 0
        ? `（修改字段：${patchedFieldLabels.join('、')}）`
        : ''
    const summaryText = `${opLabel} · ${tableLabel}${titlePart}${fieldPart}`

    items.push({
      key: `${op}:${table}:${cleanText(entry.source_document_id || entry.target_document_id) || index}:${index}`,
      op,
      rawOp,
      opLabel,
      table,
      tableLabel,
      documentTitle,
      patchedFields,
      patchedFieldLabels,
      affectedRows: parsedRows,
      summaryText,
    })
  })

  return {
    items,
    totalOps: items.length,
    deleteCount,
    updateCount,
    insertCount,
  }
}

export function computeCopyQcDiff(params: {
  sourceResults?: ReadonlyArray<QcDiffRuleResultLike> | null
  copyResults?: ReadonlyArray<QcDiffRuleResultLike> | null
  diffReceipt?: ReadonlyArray<CopyDiffReceiptEntry> | null
}): CopyQcDiffResult {
  const sourceList = Array.isArray(params.sourceResults) ? params.sourceResults : []
  const copyList = Array.isArray(params.copyResults) ? params.copyResults : []

  const sourceMap = new Map<string, QcDiffRuleResultLike>()
  const copyMap = new Map<string, QcDiffRuleResultLike>()
  const orderedIds: string[] = []
  const seenIds = new Set<string>()

  const register = (
    item: QcDiffRuleResultLike,
    targetMap: Map<string, QcDiffRuleResultLike>,
  ) => {
    const id = resolveDiffRuleId(item)
    if (!id) return
    const key = id.toUpperCase()
    targetMap.set(key, item)
    if (!seenIds.has(key)) {
      seenIds.add(key)
      orderedIds.push(key)
    }
  }

  for (const item of sourceList) register(item, sourceMap)
  for (const item of copyList) register(item, copyMap)

  const flippedRules: FlippedQcRuleItem[] = []
  let unchangedCount = 0
  let uncomparedSourceOnlyCount = 0
  let uncomparedCopyOnlyCount = 0
  let newlyFailedCount = 0
  let newlyPassedCount = 0
  let scopeChangedCount = 0

  for (const key of orderedIds) {
    const beforeItem = sourceMap.get(key)
    const afterItem = copyMap.get(key)
    // 定向质控（仅跑部分规则）对比全量原病历基线时，单侧未执行的规则不计入“翻转”，单独计入未纳入本次对比数。
    if (!beforeItem || !afterItem) {
      if (beforeItem && !afterItem) uncomparedSourceOnlyCount += 1
      else if (!beforeItem && afterItem) uncomparedCopyOnlyCount += 1
      continue
    }
    const ruleId = resolveDiffRuleId(afterItem) || resolveDiffRuleId(beforeItem) || key
    const beforeStatus = normalizeQcDiffStatus(beforeItem.status)
    const afterStatus = normalizeQcDiffStatus(afterItem.status)

    if (beforeStatus === afterStatus) {
      unchangedCount += 1
      continue
    }

    const direction = classifyQcDiffDirection(beforeStatus, afterStatus)
    if (direction === 'newly_failed') newlyFailedCount += 1
    else if (direction === 'newly_passed') newlyPassedCount += 1
    else scopeChangedCount += 1

    flippedRules.push({
      ruleId,
      ruleName: resolveRuleName(afterItem, beforeItem, ruleId),
      sourceDocument: cleanText(afterItem.source_document || beforeItem.source_document),
      beforeStatus,
      afterStatus,
      beforeStatusLabel: formatQcDiffStatusLabel(beforeStatus, beforeItem.display_status),
      afterStatusLabel: formatQcDiffStatusLabel(afterStatus, afterItem.display_status),
      beforeTone: getQcDiffStatusTone(beforeStatus),
      afterTone: getQcDiffStatusTone(afterStatus),
      beforeReason: resolveRuleReason(beforeItem),
      afterReason: resolveRuleReason(afterItem),
      direction,
      directionLabel: DIRECTION_LABELS[direction],
    })
  }

  flippedRules.sort((left, right) => {
    const dirDiff = DIRECTION_ORDER[left.direction] - DIRECTION_ORDER[right.direction]
    if (dirDiff !== 0) return dirDiff
    return left.ruleId.localeCompare(right.ruleId)
  })

  const totalCompared = unchangedCount + flippedRules.length
  const uncomparedCount = uncomparedSourceOnlyCount + uncomparedCopyOnlyCount

  return {
    flippedRules,
    unchangedCount,
    totalCompared,
    uncomparedCount,
    uncomparedSourceOnlyCount,
    uncomparedCopyOnlyCount,
    newlyFailedCount,
    newlyPassedCount,
    scopeChangedCount,
    diffReceiptSummary: summarizeDiffReceipt(params.diffReceipt),
  }
}
