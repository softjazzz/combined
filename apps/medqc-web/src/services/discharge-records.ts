import { DISCHARGE_RECORD_TIMEOUT_MS } from '@/config/requestTimeouts'
import { apiClient, type ApiRequestConfig } from '@/services/apiService'
import { extractApiErrorMessageFromError, normalizeApiSuccess } from '@/utils/api-envelope'

export type DischargeModel = 'qwen4-35b-a3b' | 'qwen3.8-flash'

export type ProseFieldKey = 'entry' | 'course' | 'condition' | 'advice'
export type StructuredFieldKey = 'admission_dx' | 'discharge_dx' | 'medication'

export const SECTION_TITLES: Record<string, string> = {
  admission_dx: '入院诊断',
  discharge_dx: '出院诊断',
  entry: '入院情况',
  course: '诊疗经过',
  condition: '出院情况',
  advice: '出院医嘱',
  medication: '出院带药',
}

export interface DischargeCase {
  institute_id: string
  patient_id: string
  visit_id: string
}

export interface AuthorizedPatientIdentity extends DischargeCase {
  name: string
  sex: string
  age: string
  department: string
  admission: string
  discharge: string
  stay_days?: number | null
  mode?: 'inpatient' | 'replay' | string
  hospitalization_status?: 'inpatient' | 'discharged' | string
  inpat_no?: string | null
  mr_no?: string
  source?: string
}

export interface Evidence {
  document_id: string
  document_type: string
  title: string
  time: string
  quote: string
  event: string
}

export interface DraftField {
  key: string
  title: string
  text: string
  source: string
  locked: boolean
  ai_written?: boolean
  evidence: Evidence[]
}

export interface AdviceAdmission {
  admitted: boolean
  candidate_count: number
  reason: string
  candidates: Evidence[]
  verified_items?: string[]
  unverified_items?: { text: string; status: string; reason: string }[]
}

export interface EventTimelineItem {
  event_key: string
  event: string
  day: number
  date: string
  time: string
  title: string
  document_id: string
  document_type: string
  quote: string
  status: 'covered' | 'ambiguous' | 'missing' | 'conflict'
  note: string
}

export interface DocumentIndexItem {
  document_id: string
  document_type: string
  title: string
  time: string
  day: number
  category: string
  excerpt: string
}

export interface Verification {
  prescription: 'available' | 'empty' | 'unavailable'
  opinions: (Evidence & { timing: 'within' | 'late' | 'unknown'; suggested?: boolean })[]
  diagnoses: { title: string; document_id: string; text: string; differs: boolean }[]
  late_diagnosis: boolean
  advice_admission?: AdviceAdmission
  event_timeline?: EventTimelineItem[]
  document_index?: DocumentIndexItem[]
}

export type MaterialSourceStatus =
  | 'available'
  | 'empty_confirmed'
  | 'pending_report'
  | 'unknown_coverage'
  | 'not_integrated'
  | 'query_failed'
  | 'unauthorized'

export interface MaterialCoverageSource {
  source_key: string
  label: string
  status: MaterialSourceStatus
  status_label: string
  count?: number | null
  latest_time?: string
  basis?: string
}

export interface HisLiveSyncState {
  enabled: boolean
  status: string
  label: string
}

export interface MaterialCoverage {
  refreshed_at: string
  refresh_mode: string
  his_live_sync?: HisLiveSyncState
  inpatient_mode_notice?: string
  sources: MaterialCoverageSource[]
  summary_warnings: string[]
}

export interface LabTrendPoint {
  value_raw: string
  value_num?: number | null
  unit: string
  time: string
  reference_range?: string
  abnormal_indicator?: string
  document_id?: string
  source_title?: string
}

export interface LabTrendItem {
  trend_key: string
  canonical_name: string
  raw_names: string[]
  specimen?: string
  unit: string
  is_abnormal_series: boolean
  point_count: number
  points: LabTrendPoint[]
  numeric_change: string
  reference_shift: string
  clinical_direction: string
  insert_text: string
  source_document_ids: string[]
  warnings: string[]
}

export interface LabTrendsResult {
  items: LabTrendItem[]
  unmerged_notes: string[]
  total_count: number
  abnormal_count: number
}

export interface DraftQcEvidenceRef {
  document_id?: string
  document_type?: string
  title?: string
  quote?: string
  time?: string
}

export interface DraftQcMustFixItem {
  id: string
  rule_id?: string
  field_key?: string
  message: string
  source?: string
  evidence_refs?: DraftQcEvidenceRef[]
  can_ai_fix?: boolean
}

export interface DraftQcTargetedCheckItem {
  id: string
  task_key?: string
  rule_id?: string
  field_key?: string
  message: string
  evidence_refs?: DraftQcEvidenceRef[]
  can_ai_fix?: boolean
}

export type DraftQcNoticeSubStatus =
  | 'evidence_insufficient'
  | 'not_at_eval_point'
  | 'execution_failed'
  | 'paused'
  | 'info'

export interface DraftQcNoticeItem {
  id: string
  rule_id?: string
  sub_status: DraftQcNoticeSubStatus
  field_key?: string
  message: string
  next_step?: string
  evidence_refs?: DraftQcEvidenceRef[]
  can_ai_fix?: false
}

export interface DraftQcPassedRule {
  rule_id: string
  title?: string
  message?: string
}

export interface DraftQcStats {
  must_fix: number
  targeted_check: number
  evidence_insufficient: number
  not_at_eval_point: number
  execution_failed: number
  passed: number
}

export interface DraftQcResult {
  must_fix: DraftQcMustFixItem[]
  targeted_check: DraftQcTargetedCheckItem[]
  notice_or_unassessed: DraftQcNoticeItem[]
  passed_rules: (string | DraftQcPassedRule)[]
  stats: DraftQcStats
  draft_consumed_fingerprint?: string
}

export type SupplementCategory =
  | 'writing_instruction'
  | 'pending_intent'
  | 'doctor_confirmed_fact'
  | 'emr_derived'

export interface ConfirmedSupplementInput {
  supplement_id?: string
  category: SupplementCategory
  text: string
  field_key?: string
  confirmed_at?: string
}

export interface StyleProfileOption {
  profile_key?: string
  key?: string
  display_name: string
  detail_level?: string
  source?: string
  is_default?: boolean
  description?: string
}

export interface AvailableStylesCatalog {
  active?: StyleProfileOption
  options: StyleProfileOption[]
}

export interface ManualRange {
  start: number
  end: number
  field_key?: string
  label?: string
}

export interface DiffOp {
  op: 'equal' | 'delete' | 'insert'
  text: string
  old_start?: number
  old_end?: number
  new_start?: number
  new_end?: number
}

export interface DischargeDraft {
  verification: Verification
  mode: 'inpatient' | 'replay'
  admission: string
  discharge: string
  discharge_source: string
  deadline: string
  reminders: string[]
  department: string
  notice: string
  oncology: boolean
  method: string
  generation?: {
    model: DischargeModel
    selected: number
    rewritten: number
    rejected: number
    local_sections: string[]
    elapsed_ms: number
    pipeline?: 'flash_c' | 'selector'
    advice_blocked?: boolean
    event_summary?: {
      total: number
      covered: number
      ambiguous: number
      missing: number
      conflict?: number
    }
  }
  can_review: boolean
  version: string
  fields: DraftField[]
  warnings: string[]
  blockers: string[]
  patient_identity?: AuthorizedPatientIdentity
  coverage?: MaterialCoverage
  lab_trends?: LabTrendsResult
  draft_qc?: DraftQcResult
  draft_revision?: number
  available_styles?: StyleProfileOption[] | AvailableStylesCatalog
}

export interface PrepareResult {
  mode: 'inpatient' | 'replay'
  admission: string
  discharge: string
  discharge_source: string
  deadline: string
  department: string
  oncology: boolean
  can_review: boolean
  version: string
  fields: DraftField[]
  verification: Verification
  warnings: string[]
  blockers: string[]
  patient_identity?: AuthorizedPatientIdentity
  coverage?: MaterialCoverage
  lab_trends?: LabTrendsResult
  available_styles?: StyleProfileOption[] | AvailableStylesCatalog
  default_style_key?: string
  draft_revision?: number
  has_saved_session?: boolean
  saved_session_updated_at?: string | null
}

export interface GenerateDraftOptions {
  model?: DischargeModel
  style_profile_key?: string
  writing_instructions?: string[] | string
  confirmed_supplements?: ConfirmedSupplementInput[]
  draft_diagnosis_overrides?: Record<string, string>
  confirm_overwrite_existing?: boolean
  expected_revision?: number
}

export interface ReviewOutput {
  text: string
  docx: string
  pdf: string
  sections?: Record<string, string>
  completed_at?: string
}

export interface CheckResult {
  pending?: string[]
  issues: string[]
  check_id: string
  tasks: Record<string, string>
  event_timeline?: EventTimelineItem[]
  draft_qc?: DraftQcResult
  affects_medication_confirmation?: boolean
}

export interface CheckRequest extends DischargeCase {
  version: string
  values: Record<string, string>
  medication_decision: 'verify' | 'none' | 'pending'
  none_reason: string
  confirmed_supplements?: ConfirmedSupplementInput[]
  draft_revision?: number
}

export interface ReviseSectionRequest extends DischargeCase {
  version: string
  field_key: ProseFieldKey
  values: Record<string, string>
  instruction: string
  selection_start?: number
  selection_end?: number
  manual_ranges?: ManualRange[]
  confirmed_supplements?: ConfirmedSupplementInput[]
  model?: DischargeModel
  draft_revision?: number
}

export interface RejectedExpansionItem {
  text?: string
  reason?: string
  category?: string
}

export interface ReviseSectionResult {
  field_key: ProseFieldKey
  original_text: string
  candidate_text?: string
  revised_text?: string
  diff_ops: DiffOp[]
  touched_manual_ranges: ManualRange[]
  requires_manual_overwrite_confirm?: boolean
  l1_issues: string[]
  rejected_unconfirmed_expansions: (string | RejectedExpansionItem)[]
  affects_medication_confirmation: boolean
  warning?: string
  blocked?: boolean
  blocked_reason?: string
  draft_revision?: number
}

export interface DraftHistoryEntry {
  draft_revision: number
  values: Record<string, string>
  saved_at?: string
  label?: string
}

export interface MaterialChangeFieldDiff {
  key: string
  title: string
  saved_text: string
  current_text: string
  locked: boolean
}

export interface MaterialChangeDetails {
  saved_version: string
  current_version: string
  affected_fields: string[]
  locked_field_diffs: MaterialChangeFieldDiff[]
  prescription_status?: Verification['prescription'] | string
}

export interface DraftSessionState {
  exists?: boolean
  draft_revision: number
  material_version: string
  values: Record<string, string>
  confirmed_supplements?: ConfirmedSupplementInput[]
  manual_ranges?: Record<string, ManualRange[]>
  medication_decision?: CheckRequest['medication_decision']
  none_reason?: string
  history?: DraftHistoryEntry[]
  updated_at?: string
  current_material_version?: string
  material_changed?: boolean
  material_change_details?: MaterialChangeDetails
  prepared?: DischargeDraft
  patient_identity?: AuthorizedPatientIdentity
}

export interface SaveDraftSessionRequest extends DischargeCase {
  expected_revision: number
  material_version: string
  values: Record<string, string>
  confirmed_supplements?: ConfirmedSupplementInput[]
  manual_ranges?: Record<string, ManualRange[]>
  medication_decision?: CheckRequest['medication_decision']
  none_reason?: string
  action?: 'save' | 'undo'
}

export function normalizeStyleOptions(
  input?: StyleProfileOption[] | AvailableStylesCatalog | null,
): { activeKey: string; options: { key: string; display_name: string; is_default?: boolean }[] } {
  if (!input) return { activeKey: '', options: [] }
  const rawList = Array.isArray(input) ? input : input.options || []
  const activeObj = Array.isArray(input) ? undefined : input.active || undefined
  const activeKey = Array.isArray(input)
    ? rawList.find((item) => item.is_default)?.profile_key ||
      rawList.find((item) => item.is_default)?.key ||
      ''
    : activeObj?.profile_key || activeObj?.key || ''
  const options = rawList
    .map((item) => {
      const key = item.profile_key || item.key || ''
      return {
        key,
        display_name: item.display_name || key,
        is_default: Boolean(item.is_default || (activeKey && key === activeKey)),
      }
    })
    .filter((item) => Boolean(item.key))
  if (activeKey && !options.some((item) => item.key === activeKey)) {
    options.unshift({
      key: activeKey,
      display_name: activeObj?.display_name || activeKey,
      is_default: true,
    })
  }
  return { activeKey, options }
}

export class SavedDraftExistsError extends Error {
  status = 409
  code = 'saved_draft_exists'
  currentRevision: number
  changedFields: string[]
  materialVersion?: string
  updatedAt?: string
  detail?: unknown

  constructor(
    message: string,
    currentRevision: number,
    detail?: unknown,
    opts?: { changedFields?: string[]; materialVersion?: string; updatedAt?: string },
  ) {
    super(message)
    this.name = 'SavedDraftExistsError'
    this.currentRevision = currentRevision
    this.changedFields = opts?.changedFields ?? []
    this.materialVersion = opts?.materialVersion
    this.updatedAt = opts?.updatedAt
    this.detail = detail
  }
}

export class DraftRevisionConflictError extends Error {
  status = 409
  serverRevision?: number
  changedFields: string[]
  serverValues?: Record<string, string>
  updatedAt?: string
  detail?: unknown

  constructor(
    message: string,
    serverRevision?: number,
    detail?: unknown,
    opts?: { changedFields?: string[]; serverValues?: Record<string, string>; updatedAt?: string },
  ) {
    super(message)
    this.name = 'DraftRevisionConflictError'
    this.serverRevision = serverRevision
    this.changedFields = opts?.changedFields ?? []
    this.serverValues = opts?.serverValues
    this.updatedAt = opts?.updatedAt
    this.detail = detail
  }
}

interface ReviewResult {
  issues: string[]
  output?: ReviewOutput
}

async function post<T>(
  action: string,
  body: Record<string, unknown>,
  signal: AbortSignal,
): Promise<T> {
  const config: ApiRequestConfig = {
    timeout: DISCHARGE_RECORD_TIMEOUT_MS,
    signal,
    skipErrorToast: true,
  }
  try {
    const response = await apiClient.post('/api/v1/discharge-records/' + action, body, config)
    const result = normalizeApiSuccess<T>(response.data)
    if (!result.success || !result.data) throw new Error(result.message || '出院记录请求失败')
    return result.data
  } catch (err: unknown) {
    const anyErr = err as { response?: { status?: number; data?: Record<string, unknown> } }
    if (anyErr?.response?.status === 409) {
      const data = anyErr.response.data || {}
      const detail = (data.detail ?? data.data ?? data) as Record<string, unknown>
      if (detail?.code === 'saved_draft_exists') {
        const rev =
          typeof detail?.current_revision === 'number'
            ? detail.current_revision
            : typeof detail?.draft_revision === 'number'
              ? detail.draft_revision
              : 1
        const changedFields = Array.isArray(detail?.changed_fields)
          ? detail.changed_fields.map((item) => String(item))
          : []
        const materialVersion =
          typeof detail?.material_version === 'string' ? detail.material_version : undefined
        const updatedAt = typeof detail?.updated_at === 'string' ? detail.updated_at : undefined
        const msg = extractApiErrorMessageFromError(
          err,
          `当前病例已有已暂存草稿（修订 #${rev}），请先选择恢复已有草稿或确认重新生成`,
        )
        throw new SavedDraftExistsError(msg, rev, detail, {
          changedFields,
          materialVersion,
          updatedAt,
        })
      }
      const serverRev =
        typeof detail?.current_revision === 'number'
          ? detail.current_revision
          : typeof detail?.draft_revision === 'number'
            ? detail.draft_revision
            : undefined
      if (typeof serverRev === 'number') {
        const changedFields = Array.isArray(detail?.changed_fields)
          ? detail.changed_fields.map((item) => String(item))
          : []
        const serverValues =
          detail?.server_values && typeof detail.server_values === 'object'
            ? Object.fromEntries(
                Object.entries(detail.server_values as Record<string, unknown>).map(([k, v]) => [
                  k,
                  String(v ?? ''),
                ]),
              )
            : undefined
        const updatedAt = typeof detail?.updated_at === 'string' ? detail.updated_at : undefined
        const msg = extractApiErrorMessageFromError(err, '草稿版本已过期，请核对最新修订后重新自检')
        throw new DraftRevisionConflictError(msg, serverRev, detail, {
          changedFields,
          serverValues,
          updatedAt,
        })
      }
    }
    throw err
  }
}

export function prepareDraft(identity: DischargeCase, signal: AbortSignal) {
  return post<PrepareResult>('prepare', { ...identity }, signal)
}

export function generateDraft(
  identity: DischargeCase,
  signal: AbortSignal,
  modelOrOptions?: DischargeModel | GenerateDraftOptions,
) {
  if (!modelOrOptions) {
    return post<DischargeDraft>('generate', { ...identity }, signal)
  }
  if (typeof modelOrOptions === 'string') {
    return post<DischargeDraft>('generate', { ...identity, model: modelOrOptions }, signal)
  }
  const payload: Record<string, unknown> = { ...identity }
  if (modelOrOptions.model) payload.model = modelOrOptions.model
  if (modelOrOptions.style_profile_key) payload.style_profile_key = modelOrOptions.style_profile_key
  if (Array.isArray(modelOrOptions.writing_instructions)) {
    const cleaned = modelOrOptions.writing_instructions.map((s) => s.trim()).filter(Boolean)
    if (cleaned.length) payload.writing_instructions = cleaned
  } else if (
    typeof modelOrOptions.writing_instructions === 'string' &&
    modelOrOptions.writing_instructions.trim()
  ) {
    payload.writing_instructions = modelOrOptions.writing_instructions
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean)
  }
  if (modelOrOptions.confirmed_supplements?.length) {
    payload.confirmed_supplements = modelOrOptions.confirmed_supplements
  }
  if (
    modelOrOptions.draft_diagnosis_overrides &&
    Object.keys(modelOrOptions.draft_diagnosis_overrides).length > 0
  ) {
    payload.draft_diagnosis_overrides = modelOrOptions.draft_diagnosis_overrides
  }
  if (modelOrOptions.confirm_overwrite_existing) {
    payload.confirm_overwrite_existing = true
  }
  if (typeof modelOrOptions.expected_revision === 'number') {
    payload.expected_revision = modelOrOptions.expected_revision
  }
  return post<DischargeDraft>('generate', payload, signal)
}

export function reviseSection(body: ReviseSectionRequest, signal: AbortSignal) {
  return post<ReviseSectionResult>('revise', body as unknown as Record<string, unknown>, signal)
}

export function checkDraft(body: CheckRequest, signal: AbortSignal) {
  return post<CheckResult>('check', body as unknown as Record<string, unknown>, signal)
}

export function reviewDraft(
  request: CheckRequest,
  checkId: string,
  acknowledged: string[],
  signal: AbortSignal,
) {
  const body = { ...request, confirmed: true, check_id: checkId, acknowledged }
  return post<ReviewResult>('review', body as unknown as Record<string, unknown>, signal)
}

export function fetchLabTrends(identity: DischargeCase, signal: AbortSignal, onlyAbnormal = false) {
  return post<LabTrendsResult>('lab-trends', { ...identity, only_abnormal: onlyAbnormal }, signal)
}

export function loadDraftSession(identity: DischargeCase, signal: AbortSignal) {
  return post<DraftSessionState>('draft-session/load', { ...identity }, signal)
}

export async function saveDraftSession(
  body: SaveDraftSessionRequest,
  signal: AbortSignal,
): Promise<DraftSessionState> {
  const config: ApiRequestConfig = {
    timeout: DISCHARGE_RECORD_TIMEOUT_MS,
    signal,
    skipErrorToast: true,
  }
  try {
    const response = await apiClient.put('/api/v1/discharge-records/draft-session', body, config)
    const result = normalizeApiSuccess<DraftSessionState>(response.data)
    if (!result.success || !result.data) throw new Error(result.message || '暂存草稿失败')
    return result.data
  } catch (err: unknown) {
    const anyErr = err as { response?: { status?: number; data?: Record<string, unknown> } }
    if (anyErr?.response?.status === 409) {
      const data = anyErr.response.data || {}
      const detail = (data.detail ?? data.data ?? data) as Record<string, unknown>
      if (detail?.code === 'saved_draft_exists') {
        const rev =
          typeof detail?.current_revision === 'number'
            ? detail.current_revision
            : typeof detail?.draft_revision === 'number'
              ? detail.draft_revision
              : 1
        const changedFields = Array.isArray(detail?.changed_fields)
          ? detail.changed_fields.map((item) => String(item))
          : []
        const materialVersion =
          typeof detail?.material_version === 'string' ? detail.material_version : undefined
        const updatedAt = typeof detail?.updated_at === 'string' ? detail.updated_at : undefined
        const msg = extractApiErrorMessageFromError(
          err,
          `当前病例已有已暂存草稿（修订 #${rev}），请先选择恢复已有草稿或确认重新生成`,
        )
        throw new SavedDraftExistsError(msg, rev, detail, {
          changedFields,
          materialVersion,
          updatedAt,
        })
      }
      const serverRev =
        typeof detail?.current_revision === 'number'
          ? detail.current_revision
          : typeof detail?.draft_revision === 'number'
            ? detail.draft_revision
            : typeof data.draft_revision === 'number'
              ? data.draft_revision
              : undefined
      const changedFields = Array.isArray(detail?.changed_fields)
        ? detail.changed_fields.map((item) => String(item))
        : []
      const serverValues =
        detail?.server_values && typeof detail.server_values === 'object'
          ? Object.fromEntries(
              Object.entries(detail.server_values as Record<string, unknown>).map(([k, v]) => [
                k,
                String(v ?? ''),
              ]),
            )
          : undefined
      const updatedAt = typeof detail?.updated_at === 'string' ? detail.updated_at : undefined
      const msg = extractApiErrorMessageFromError(err, '草稿已在其他窗口更新，请核对后重新保存')
      throw new DraftRevisionConflictError(msg, serverRev, detail, {
        changedFields,
        serverValues,
        updatedAt,
      })
    }
    throw err
  }
}

export function downloadReviewed(output: ReviewOutput, format: 'pdf' | 'docx') {
  const bytes = Uint8Array.from(atob(output[format]), (char) => char.charCodeAt(0))
  const type =
    format === 'pdf'
      ? 'application/pdf'
      : 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
  const url = URL.createObjectURL(new Blob([bytes], { type }))
  const link = document.createElement('a')
  link.href = url
  link.download = '出院记录.' + format
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

const REVIEWED_SEVEN_FIELD_KEYS = [
  'admission_dx',
  'entry',
  'course',
  'discharge_dx',
  'condition',
  'advice',
  'medication',
] as const

export interface ReviewedJsonPayload {
  schema: 'medqc.discharge_record.reviewed.v1'
  completed_at: string
  non_electronic_signature: true
  sections: Record<string, string>
  text: string
}

/** 严格从已审核 output 构造七字段同源 JSON，绝不读取未审核草稿状态。 */
export function buildReviewedJsonPayload(output: ReviewOutput): ReviewedJsonPayload {
  const sections: Record<string, string> = {}
  for (const key of REVIEWED_SEVEN_FIELD_KEYS) {
    sections[key] = extractReviewedSectionText(output, key)
  }
  return {
    schema: 'medqc.discharge_record.reviewed.v1',
    completed_at: output.completed_at ?? '',
    non_electronic_signature: true,
    sections,
    text: output.text,
  }
}

export function downloadReviewedJson(output: ReviewOutput) {
  const payload = buildReviewedJsonPayload(output)
  const blob = new Blob([JSON.stringify(payload, null, 2)], {
    type: 'application/json;charset=utf-8',
  })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = '出院记录.json'
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

/**
 * 严格从已审核 output.sections[key] 读取分章文本；
 * 若旧后端暂未返回 sections，则仅从已审核 output.text 解析对应【章节标题】段，绝不读取未审核草稿。
 */
export function extractReviewedSectionText(
  output: ReviewOutput,
  key: string,
  title?: string,
): string {
  if (output.sections && Object.prototype.hasOwnProperty.call(output.sections, key)) {
    return output.sections[key] ?? ''
  }
  const headingTitle = title || SECTION_TITLES[key]
  if (!headingTitle || !output.text) return ''
  const marker = `【${headingTitle}】`
  const lines = output.text.split(/\r?\n/)
  const startIdx = lines.findIndex((line) => line.trim() === marker)
  if (startIdx < 0) return ''
  const collected: string[] = []
  for (let i = startIdx + 1; i < lines.length; i += 1) {
    const line = lines[i]
    if (/^【.+】$/.test(line.trim()) || line.trim().startsWith('审核完成时间：')) break
    collected.push(line)
  }
  return collected.join('\n').trim()
}

const MEDICATION_IMPACT_RE =
  /(停药|停用|暂停|换药|改用|调量|加量|减量|拒药|带药|出院用药|出院处方|处方|服药|口服|静滴|静脉|皮下注射|肌注|每日\d*次|一日\d*次|\b(?:qd|bid|tid|qid|qn|prn|po|iv|im|ih)\b|\d+(?:\.\d+)?\s*(?:mg|g|ug|μg|ml|mL|IU|U|片|粒|支|袋|丸|滴))/iu

/**
 * 前端侧跨章节用药改动判定（与后端 revision.affects_medication_confirmation 保持一致）：
 * - advice / medication 任意改动直接返回 true
 * - 其他正文章节（course / condition / entry）若增删文本涉及停药/换药/调量/带药/处方等关键词，返回 true
 */
export function detectMedicationImpact(
  fieldKey: string,
  oldText: string,
  newText: string,
): boolean {
  if (fieldKey === 'advice' || fieldKey === 'medication') return true
  if (oldText === newText) return false
  const oldLines = new Set(
    (oldText || '')
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean),
  )
  const newLines = new Set(
    (newText || '')
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean),
  )
  const changedSegments: string[] = []
  for (const line of newLines) {
    if (!oldLines.has(line)) changedSegments.push(line)
  }
  for (const line of oldLines) {
    if (!newLines.has(line)) changedSegments.push(line)
  }
  const delta = changedSegments.join('\n') || newText
  return MEDICATION_IMPACT_RE.test(delta)
}
