import { computed, nextTick, reactive, ref, shallowRef, type ComputedRef, type Ref } from 'vue'
import { isAxiosError } from 'axios'
import {
  DISCHARGE_RECORD_TIMEOUT_MS,
  PATIENT_PANORAMA_SKELETON_TIMEOUT_MS,
  STANDARD_REQUEST_TIMEOUT_MS,
} from '@/config/requestTimeouts'
import { apiClient, type ApiRequestConfig } from '@/services/apiService'
import { extractApiErrorMessageFromError, normalizeApiSuccess } from '@/utils/api-envelope'
import { clinicalSourceForRequest } from '@/utils/clinical-source'

export const WARD_ASSISTANT_API_BASE = '/api/v1/ward-assistant'

export type WardWindowKind = 'since_last' | '24h' | '48h' | 'custom'
export type WardRosterSort = 'priority' | 'bed' | 'visit'
type WardApiRosterFilter = 'all' | 'has_new' | 'starred' | 'post_op'
export type WardRosterFilter = WardApiRosterFilter | 'new_report' | 'new_consultation' | 'new_critical'
export type WardSignalStatus = 'ok' | 'partial' | 'unavailable'
export type WardSourceState = 'ok' | 'missing' | 'error'

export type WardTodoCategory =
  | 'review'
  | 'pending_report'
  | 'consult'
  | 'pre_op'
  | 'discharge'
  | 'memo'

export type WardTodoSourceType = 'manual' | 'plan_tracking' | 'daily_note_plan' | 'mdt_handoff'
export type WardTodoStatus = 'open' | 'done' | 'deferred' | 'archived'
export type WardDailyNoteType = 'daily_course' | 'senior_round'
export type WardRewriteAction = 'concise' | 'evolution' | 'plan_clarity' | 'custom'

export interface WardCaseRef {
  institute_id: string
  patient_id: string
  visit_id: string
}

export interface WardMetricAvailability {
  new_report: boolean
  new_consultation: boolean
  new_critical: boolean
  post_op: boolean
  admission?: boolean
}

export interface WardSourceStatusItem {
  source: string
  label: string
  status: WardSourceState
  detail?: string
}

export interface WardRosterPatient {
  institute_id: string
  patient_id: string
  visit_id: string
  name: string
  sex: string
  age: string | number | null
  department: string
  bed_no: string
  diagnosis: string
  admission_date?: string
  admission_days: number | null
  post_op_days: number | null
  is_starred: boolean
  is_priority: boolean
  personal_memo: string
  shift_handover_note: string
  shift_included: boolean
  shift_sort_order: number
  last_viewed_at: string | null
  has_unread: boolean
  new_report_count: number | null
  new_consultation_count: number | null
  new_critical_count: number | null
  late_sync_count: number
  latest_clinical_time: string | null
  latest_sync_time: string | null
  open_todo_count: number
  highlight_summary?: string
}

export interface WardRosterSummary {
  new_report_count: number | null
  new_consultation_count: number | null
  new_critical_count: number | null
  post_op_count: number | null
  total_inpatients: number
  starred_count: number
}

export interface WardRosterResponse {
  scope_title: string
  clinical_source_id: string
  window: WardWindowKind
  window_start: string | null
  window_end: string | null
  last_viewed_at: string | null
  data_updated_at: string
  signal_status: WardSignalStatus
  unavailable_sources: string[]
  source_status?: WardSourceStatusItem[]
  metric_availability: WardMetricAvailability
  summary: WardRosterSummary
  truncated: boolean
  total_authorized: number
  cap: number
  roster_coverage_status?: string
  roster_coverage_notice?: string
  patients: WardRosterPatient[]
}

export interface WardRosterRequest {
  window?: WardWindowKind
  custom_since?: string
  sort?: WardRosterSort
  filter?: WardApiRosterFilter
  q?: string
  clinical_source_id?: string
}

export interface WardWatermarkRequest {
  scope?: 'global' | 'case'
  institute_id?: string
  patient_id?: string
  visit_id?: string
  clinical_source_id?: string
}

export interface WardWatermarkResponse {
  scope: 'global' | 'case'
  last_viewed_at: string
}

export interface WardCaseDynamicItem {
  dynamic_id: string
  kind: 'critical' | 'report' | 'consult' | 'order' | 'note' | 'other'
  category_label: string
  title: string
  summary: string
  clinical_time: string
  sync_time: string | null
  is_late_sync: boolean
  is_revised: boolean
  severity: 'danger' | 'warning' | 'info' | 'neutral'
  document_id?: string
  table?: string
}

export interface WardCaseDynamicsResponse {
  case_ref: WardCaseRef
  window: WardWindowKind
  window_start: string | null
  window_end: string | null
  signal_status: WardSignalStatus
  unavailable_sources: string[]
  source_status: WardSourceStatusItem[]
  items: WardCaseDynamicItem[]
}

export interface WardPatientStateUpdateRequest extends WardCaseRef {
  is_starred?: boolean
  is_priority?: boolean
  personal_memo?: string
  shift_handover_note?: string
  shift_included?: boolean
  shift_sort_order?: number
  clinical_source_id?: string
}

export interface WardPatientStateResponse extends WardCaseRef {
  is_starred: boolean
  is_priority: boolean
  personal_memo: string
  shift_handover_note: string
  shift_included: boolean
  shift_sort_order: number
  last_viewed_at: string | null
  updated_at: string
}

export interface WardHandoverOrderItem extends WardCaseRef {
  shift_included: boolean
  shift_sort_order: number
  shift_handover_note?: string
}

export interface WardTodoItem {
  todo_id: string
  institute_id: string
  patient_id: string
  visit_id: string
  patient_name?: string
  bed_no?: string
  category: WardTodoCategory
  source_type: WardTodoSourceType
  content: string
  due_date: string
  due_bucket: 'overdue' | 'today' | 'tomorrow' | 'done'
  status: WardTodoStatus
  completed_at: string | null
  created_at: string
  updated_at: string
}

export interface WardTodoCounts {
  open_all: number
  overdue: number
  today: number
  tomorrow: number
  done: number
}

export interface WardTodoListResponse {
  hospital_today: string
  counts: WardTodoCounts
  items: WardTodoItem[]
}

export interface WardTodoCreateInput extends WardCaseRef {
  category: WardTodoCategory
  source_type?: WardTodoSourceType
  content: string
  due_date?: string
  due_preset?: 'today' | 'tomorrow'
  source_ref_hash?: string
}

export interface WardTodoPatchRequest {
  content?: string
  category?: WardTodoCategory
  due_date?: string
  status?: WardTodoStatus
  defer_to_tomorrow?: boolean
  clinical_source_id?: string
}

export interface WardDailyNoteSourceItem {
  source_id: string
  citation_index: number
  display_index?: number
  display_label?: string
  category: string
  category_label: string
  title: string
  snippet: string
  time: string
  sync_time?: string | null
  is_late_sync?: boolean
  table: string
  document_id?: string
  default_selected?: boolean
}

export interface WardSeniorRoundAvailability {
  found: boolean
  physician_name: string
  physician_title: string
  record_time: string
  excerpt: string
  document_id?: string
}

export interface WardDailyNoteParagraph {
  text: string
  citation_ids: string[]
  needs_verify: boolean
  verify_reason: string
}

export interface WardDailyNoteCitation {
  source_id: string
  index: number
  display_index?: number
  display_label?: string
  title: string
  category_label: string
  time: string
  snippet: string
  document_id?: string
  table?: string
}

export interface WardExtractedPlanItem {
  content: string
  category: WardTodoCategory
  suggested_due_date: string | null
  needs_date_confirmation?: boolean
  date_hint?: string
}

export interface WardDailyNoteQualityChecks {
  invalid_citations_removed: string[]
  order_execution_warnings: string[]
  copy_similarity_ratio: number
  copy_sentence_coverage: number
  copy_warning: boolean
  relative_date_warnings: string[]
  fabricated_vitals_warnings: string[]
}

export interface WardDailyNoteDraft {
  draft_id: string
  note_type: WardDailyNoteType
  note_date: string
  revision: number
  catalog_version?: string
  selected_source_ids: string[]
  doctor_supplement: string
  senior_round_fact?: {
    source?: 'cdm' | 'doctor_confirmed'
    physician_name?: string
    physician_title?: string
    opinion?: string
    record_time?: string
  } | null
  draft_title: string
  draft_text: string
  paragraphs: WardDailyNoteParagraph[]
  citations: WardDailyNoteCitation[]
  extracted_plans: WardExtractedPlanItem[]
  quality_checks: WardDailyNoteQualityChecks
  model_info?: Record<string, unknown> | null
  updated_at?: string
}

export interface WardDailyNotePrepareResponse {
  case_ref: WardCaseRef
  note_type: WardDailyNoteType
  note_date: string
  catalog_version?: string
  has_structured_vitals: boolean
  sources: WardDailyNoteSourceItem[]
  senior_round_availability: WardSeniorRoundAvailability
  draft: WardDailyNoteDraft | null
  yesterday_plan_summary?: Array<{
    text: string
    status: string
    status_label: string
  }>
}

export interface WardDailyNoteGenerateRequest extends WardCaseRef {
  note_type: WardDailyNoteType
  note_date?: string
  selected_source_ids: string[]
  doctor_supplement: string
  senior_doctor_name?: string
  senior_doctor_title?: string
  senior_doctor_opinion?: string
  expected_revision?: number
  expected_catalog_version?: string
  clinical_source_id?: string
}

export interface WardDailyNoteRewriteRequest extends WardCaseRef {
  note_type: WardDailyNoteType
  note_date?: string
  action: WardRewriteAction
  custom_instruction?: string
  paragraph_index?: number | null
  draft_title?: string
  draft_text?: string
  paragraphs?: WardDailyNoteParagraph[]
  selected_source_ids?: string[]
  doctor_supplement?: string
  senior_doctor_name?: string
  senior_doctor_title?: string
  senior_doctor_opinion?: string
  expected_revision?: number
  expected_catalog_version?: string
  clinical_source_id?: string
}

export interface WardDailyNoteSaveDraftRequest extends WardCaseRef {
  note_type: WardDailyNoteType
  note_date?: string
  expected_revision?: number
  selected_source_ids: string[]
  doctor_supplement: string
  draft_title: string
  draft_text: string
  paragraphs?: WardDailyNoteParagraph[]
  citations?: WardDailyNoteCitation[]
  extracted_plans?: WardExtractedPlanItem[]
  quality_checks?: WardDailyNoteQualityChecks
  senior_round_fact?: WardDailyNoteDraft['senior_round_fact']
  clinical_source_id?: string
}

export interface WardMorningWorklistRow {
  institute_id: string
  patient_id: string
  visit_id: string
  bed_no: string
  name: string
  sex: string
  age: string | number | null
  diagnosis: string
  admission_days: number | null
  post_op_days: number | null
  is_starred: boolean
  focus_lines: string[]
  has_critical: boolean
  personal_memo: string
  open_todo_count: number
}

export interface WardMorningWorklistResponse {
  title: string
  generated_at: string
  signal_status: WardSignalStatus
  unavailable_sources: string[]
  metric_availability: WardMetricAvailability
  blocked: boolean
  blocked_reason: string
  truncated: boolean
  total_authorized: number
  cap: number
  rows: WardMorningWorklistRow[]
  plain_text: string
}

export interface WardSbarWorklistItem {
  institute_id: string
  patient_id: string
  visit_id: string
  bed_no: string
  name: string
  diagnosis: string
  admission_days: number | null
  post_op_days: number | null
  shift_included: boolean
  shift_sort_order: number
  situation: string
  background: string
  assessment: string
  recommendation: string
  open_todos?: string[]
}

export interface WardSbarWorklistResponse {
  title: string
  generated_at: string
  signal_status: WardSignalStatus
  unavailable_sources: string[]
  truncated?: boolean
  total_authorized?: number
  cap?: number
  items: WardSbarWorklistItem[]
  plain_text: string
}

export interface WardTomorrowWorklistGroup {
  category: WardTodoCategory
  category_label: string
  items: WardTodoItem[]
}

export interface WardTomorrowCandidateItem extends WardCaseRef {
  candidate_id: string
  patient_name?: string
  bed_no?: string
  category: WardTodoCategory
  category_label: string
  content: string
  source_type: string
  evidence_label: string
  due_date?: string
  source_ref_hash?: string
  is_candidate: true
}

export interface WardTomorrowWorklistResponse {
  title: string
  target_date: string
  generated_at: string
  total_count: number
  groups: WardTomorrowWorklistGroup[]
  candidates?: WardTomorrowCandidateItem[]
  plain_text: string
}

export class WardAssistantApiError extends Error {
  status: number
  code: string
  detail?: Record<string, unknown>

  constructor(message: string, status = 500, code = '', detail?: Record<string, unknown>) {
    super(message)
    this.name = 'WardAssistantApiError'
    this.status = status
    this.code = code
    this.detail = detail
  }
}

export const DEFAULT_WARD_AVAILABILITY: WardMetricAvailability = {
  new_report: false,
  new_consultation: false,
  new_critical: false,
  post_op: false,
}

export const DEFAULT_WARD_SUMMARY: WardRosterSummary = {
  new_report_count: null,
  new_consultation_count: null,
  new_critical_count: null,
  post_op_count: null,
  total_inpatients: 0,
  starred_count: 0,
}

export const DEFAULT_WARD_TODO_COUNTS: WardTodoCounts = {
  open_all: 0,
  overdue: 0,
  today: 0,
  tomorrow: 0,
  done: 0,
}

export interface WardClinicalDocToolMeta {
  key: 'mdt' | 'ward-round' | 'discharge'
  icon: 'mdt' | 'ward-round' | 'discharge'
  title: string
  badge: string
  description: string
  ctaLabel: string
  points: readonly string[]
}

export const WARD_CLINICAL_DOC_TOOLS: readonly WardClinicalDocToolMeta[] = [
  {
    key: 'mdt',
    icon: 'mdt',
    title: 'MDT要点',
    badge: '多学科协作',
    description: '基于患者病历自动汇总多学科讨论背景、诊疗经过、关键检验检查与待讨论议题。',
    ctaLabel: '生成MDT要点',
    points: [
      '支持在院实时、出院回放与出院后复盘取材范围',
      '关联原始病历依据，支持逐句审核、修改与多格式导出',
      '严格校验科室准入权限与患者住院三键隔离',
    ],
  },
  {
    key: 'ward-round',
    icon: 'ward-round',
    title: '查房要点',
    badge: '床旁查房',
    description: '提炼窗口期内病情变化、危急值提示、上次查房交代及床旁待核实问题，辅助高效查房。',
    ctaLabel: '生成查房要点',
    points: [
      '支持自上次查房及近 24 / 48 / 72 小时时间窗切换',
      '同步展示检验趋势、临床问题与原始病历引用定位',
      '提供管床医生 / 上级查房双视角与脱敏摘要复制',
    ],
  },
  {
    key: 'discharge',
    icon: 'discharge',
    title: '出院记录',
    badge: '出院文书',
    description: '结合入院记录、病程记录、检验趋势与出院处方，智能起草规范化出院记录草稿。',
    ctaLabel: '生成出院记录',
    points: [
      '自动装配诊断与带药信息，支持分段修订与差异对照',
      '内置草稿暂存与版本恢复机制，切换患者自动隔离',
      '集成出院草稿自检与原文依据定位，审核后导出',
    ],
  },
] as const

export function wardPatientNewCount(patient: WardRosterPatient, available: WardMetricAvailability): number {
  return (
    (available.new_report ? patient.new_report_count ?? 0 : 0) +
    (available.new_consultation ? patient.new_consultation_count ?? 0 : 0) +
    (available.new_critical ? patient.new_critical_count ?? 0 : 0)
  )
}

// 名册和患者工作区使用同一筛选条件，避免左侧只剩另一床，右侧仍可编辑原患者。
export function matchesWardRoster(
  patient: WardRosterPatient,
  search: string,
  filter: WardRosterFilter,
  signalStatus: WardSignalStatus,
  available: WardMetricAvailability,
): boolean {
  const query = search.trim().toLowerCase()
  if (query && ![patient.name, patient.bed_no, patient.visit_id, patient.diagnosis, patient.department]
    .some((field) => field?.toLowerCase().includes(query))) return false
  if (filter === 'all') return true
  if (filter === 'starred') return patient.is_starred
  if (signalStatus === 'unavailable') return false
  if (filter === 'has_new') return wardPatientNewCount(patient, available) > 0
  if (!available[filter]) return false
  if (filter === 'post_op') return patient.post_op_days !== null
  return (patient[`${filter}_count`] ?? 0) > 0
}

// 初次选床与左侧显示保持同序，不修改服务端的原始患者列表。
export function sortWardRoster(
  patients: readonly WardRosterPatient[], sort: WardRosterSort, available: WardMetricAvailability,
): WardRosterPatient[] {
  const list = [...patients]
  const hasCritical = (patient: WardRosterPatient) => available.new_critical && (patient.new_critical_count ?? 0) > 0
  return list.sort((a, b) => {
    if (sort === 'bed') {
      const ab = a.bed_no?.trim() || ''
      const bb = b.bed_no?.trim() || ''
      if (!ab && !bb) return a.visit_id.localeCompare(b.visit_id)
      if (!ab) return 1
      if (!bb) return -1
      return ab.localeCompare(bb, 'zh-CN', { numeric: true })
    }
    if (sort === 'visit') {
      return a.visit_id.localeCompare(b.visit_id)
    }
    const critDiff = Number(hasCritical(b)) - Number(hasCritical(a))
    if (critDiff !== 0) return critDiff
    const starDiff = Number(b.is_starred) - Number(a.is_starred)
    if (starDiff !== 0) return starDiff
    const newDiff = wardPatientNewCount(b, available) - wardPatientNewCount(a, available)
    if (newDiff !== 0) return newDiff
    return a.visit_id.localeCompare(b.visit_id)
  })
}

export interface WardKpiCardMeta {
  filter: Exclude<WardRosterFilter, 'all' | 'has_new' | 'starred'>
  key: string
  testId: string
  label: string
  icon: 'doc' | 'task' | 'tech_error' | 'running'
  tone: 'neutral' | 'danger'
  loading: boolean
  available: boolean
  value: number
  unit: string
  alert: boolean
  hint: string
}

export function buildWardKpiCards(
  signalStatus: WardSignalStatus,
  ma: WardMetricAvailability,
  summary: WardRosterSummary,
  loading = false,
): WardKpiCardMeta[] {
  const ok = !loading && signalStatus !== 'unavailable'
  const critAvail = ok && ma.new_critical && summary.new_critical_count !== null
  const critVal = summary.new_critical_count ?? 0
  return [
    { key: 'reports', filter: 'new_report', testId: 'wa-kpi-reports', label: '新增报告', icon: 'doc', tone: 'neutral', loading, available: ok && ma.new_report && summary.new_report_count !== null, value: summary.new_report_count ?? 0, unit: '份', alert: false, hint: '含迟到同步与修订报告' },
    { key: 'consults', filter: 'new_consultation', testId: 'wa-kpi-consults', label: '新增会诊', icon: 'task', tone: 'neutral', loading, available: ok && ma.new_consultation && summary.new_consultation_count !== null, value: summary.new_consultation_count ?? 0, unit: '例', alert: false, hint: '时间窗内会诊执行与意见' },
    { key: 'criticals', filter: 'new_critical', testId: 'wa-kpi-criticals', label: '危急值提醒', icon: 'tech_error', tone: critAvail && critVal > 0 ? 'danger' : 'neutral', loading, available: critAvail, value: critVal, unit: '条', alert: critVal > 0, hint: '查看有新增危急值的患者' },
    { key: 'postop', filter: 'post_op', testId: 'wa-kpi-postop', label: '术后在院', icon: 'running', tone: 'neutral', loading, available: ok && ma.post_op && summary.post_op_count !== null, value: summary.post_op_count ?? 0, unit: '人', alert: false, hint: '自动计时术后天数' },
  ]
}

export const WARD_TODO_CATEGORY_LABELS: Record<WardTodoCategory, string> = {
  review: '计划复查',
  pending_report: '待回报告',
  consult: '会诊跟进',
  pre_op: '拟手术',
  discharge: '拟出院',
  memo: '个人备忘',
}

export const WARD_TODO_CATEGORIES: readonly WardTodoCategory[] = [
  'review',
  'pending_report',
  'consult',
  'pre_op',
  'discharge',
  'memo',
]

export function getActiveWardClinicalSourceId(): string {
  return clinicalSourceForRequest('/api/v1/patient-panorama') || 'independent_cdm'
}

export function formatWardCitationBadge(
  item: {
    display_label?: string
    display_index?: number
    citation_index?: number
    index?: number
  },
  wrapBrackets = false,
): string {
  const rawLabel = typeof item.display_label === 'string' ? item.display_label.trim() : ''
  if (rawLabel) {
    const clean = rawLabel.replace(/^\[|\]$/g, '').trim()
    if (clean) return wrapBrackets ? `[${clean}]` : clean
  }
  const num = item.display_index ?? item.citation_index ?? item.index ?? 1
  return wrapBrackets ? `[${num}]` : String(num)
}

export function parseSbarAssessment(item: WardSbarWorklistItem): {
  baseAssessment: string
  todos: string[]
} {
  const rawA = (item.assessment || '').trim()
  const marker = '未完成待办：'
  const markerIdx = rawA.indexOf(marker)
  const baseAssessment =
    markerIdx >= 0 ? rawA.slice(0, markerIdx).replace(/[；;\s]+$/, '').trim() : rawA
  const explicitTodos = Array.isArray(item.open_todos)
    ? item.open_todos.map((t) => String(t).trim()).filter(Boolean)
    : []
  if (explicitTodos.length > 0) {
    return { baseAssessment, todos: explicitTodos }
  }
  if (markerIdx >= 0) {
    const parsed = rawA
      .slice(markerIdx + marker.length)
      .split(/[；;\n]+/)
      .map((s) => s.trim())
      .filter(Boolean)
    return { baseAssessment, todos: parsed }
  }
  return { baseAssessment: rawA, todos: [] }
}

export function normalizeCandidateTodoSourceType(raw?: string): WardTodoSourceType {
  if (raw === 'manual' || raw === 'plan_tracking' || raw === 'daily_note_plan' || raw === 'mdt_handoff') {
    return raw
  }
  return 'plan_tracking'
}

export function formatWardDateTime(raw?: string | null): string {
  if (!raw) return ''
  const trimmed = raw.trim()
  return trimmed ? trimmed.slice(0, 16).replace('T', ' ') : ''
}

export function formatWardShortTime(raw?: string | null): string {
  if (!raw) return ''
  const trimmed = raw.trim()
  if (!trimmed) return ''
  return trimmed.length >= 16 ? trimmed.slice(5, 16).replace('T', ' ') : trimmed
}

let cachedHospitalToday = ''

function addDaysToIsoDate(baseIso: string, daysOffset: number): string {
  const match = baseIso.trim().match(/^(\d{4})-(\d{2})-(\d{2})$/)
  if (!match) {
    const dt = new Date(Date.now() + daysOffset * 86_400_000)
    return `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, '0')}-${String(dt.getDate()).padStart(2, '0')}`
  }
  const dt = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]) + daysOffset))
  return `${dt.getUTCFullYear()}-${String(dt.getUTCMonth() + 1).padStart(2, '0')}-${String(dt.getUTCDate()).padStart(2, '0')}`
}

function resolveHospitalDateOffset(daysOffset: number): string {
  return addDaysToIsoDate(cachedHospitalToday, daysOffset)
}

function buildConfig(
  options: { signal?: AbortSignal; timeout?: number; params?: Record<string, unknown> } = {},
  explicitSourceId?: string,
): ApiRequestConfig {
  const sourceId = explicitSourceId || getActiveWardClinicalSourceId()
  return {
    signal: options.signal,
    timeout: options.timeout ?? STANDARD_REQUEST_TIMEOUT_MS,
    skipErrorToast: true,
    params: options.params,
    headers: { 'X-Clinical-Source': sourceId },
  }
}

function throwMappedError(error: unknown, fallback: string): never {
  if (error instanceof WardAssistantApiError) throw error
  let status = 500
  let code = ''
  let detailObj: Record<string, unknown> | undefined
  if (isAxiosError(error)) {
    status = error.response?.status ?? 500
    const data = error.response?.data as Record<string, unknown> | undefined
    const detail = data?.detail
    if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
      detailObj = detail as Record<string, unknown>
    }
    if (typeof data?.code === 'string' && data.code) {
      code = data.code
    } else if (detailObj && typeof detailObj.code === 'string' && detailObj.code) {
      code = detailObj.code
    } else if (detailObj && typeof detailObj.error === 'string' && detailObj.error) {
      code = detailObj.error
    } else if (typeof detail === 'string' && detail === 'material_catalog_changed') {
      code = detail
    }
  }
  throw new WardAssistantApiError(extractApiErrorMessageFromError(error, fallback), status, code, detailObj)
}

function unwrapData<T>(body: unknown, fallbackError: string): T {
  const normalized = normalizeApiSuccess<T>(body)
  if (!normalized.success || normalized.data === undefined) {
    throw new WardAssistantApiError(normalized.message || fallbackError, 500)
  }
  return normalized.data
}

function normalizeWarningList(raw: unknown): string[] {
  if (!Array.isArray(raw)) return []
  return raw
    .map((item) => {
      if (typeof item === 'string') return item.trim()
      if (item && typeof item === 'object') {
        const obj = item as Record<string, unknown>
        return String(obj.message || obj.matched_text || obj.matched_phrase || '').trim()
      }
      return ''
    })
    .filter(Boolean)
}

function normalizeQualityChecks(raw: unknown): WardDailyNoteQualityChecks {
  const obj = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>
  return {
    invalid_citations_removed: normalizeWarningList(obj.invalid_citations_removed),
    order_execution_warnings: normalizeWarningList(obj.order_execution_warnings),
    copy_similarity_ratio: typeof obj.copy_similarity_ratio === 'number' ? obj.copy_similarity_ratio : 0,
    copy_sentence_coverage: typeof obj.copy_sentence_coverage === 'number' ? obj.copy_sentence_coverage : 0,
    copy_warning: Boolean(obj.copy_warning),
    relative_date_warnings: normalizeWarningList(obj.relative_date_warnings),
    fabricated_vitals_warnings: normalizeWarningList(obj.fabricated_vitals_warnings),
  }
}

function normalizeCitation(raw: Record<string, unknown>, fallbackIdx: number): WardDailyNoteCitation {
  const displayIndex =
    typeof raw.display_index === 'number'
      ? raw.display_index
      : typeof raw.index === 'number'
        ? raw.index
        : typeof raw.citation_index === 'number'
          ? raw.citation_index
          : fallbackIdx + 1
  const displayLabel =
    typeof raw.display_label === 'string' && raw.display_label.trim()
      ? raw.display_label.trim()
      : undefined
  return {
    source_id: String(raw.source_id || ''),
    index: displayIndex,
    display_index: displayIndex,
    display_label: displayLabel,
    title: String(raw.title || ''),
    category_label: String(raw.category_label || ''),
    time: String(raw.time || raw.event_time || ''),
    snippet: String(raw.snippet || raw.summary || raw.excerpt || raw.title || ''),
    document_id: raw.document_id ? String(raw.document_id) : undefined,
    table: raw.table ? String(raw.table) : undefined,
  }
}

function normalizeExtractedPlan(raw: Record<string, unknown>): WardExtractedPlanItem {
  const rawDate = typeof raw.suggested_due_date === 'string' ? raw.suggested_due_date.trim() : ''
  const suggestedDueDate = rawDate || null
  return {
    content: String(raw.content || ''),
    category: (String(raw.category || 'review') as WardTodoCategory),
    suggested_due_date: suggestedDueDate,
    needs_date_confirmation: Boolean(raw.needs_date_confirmation) || !suggestedDueDate,
    date_hint: typeof raw.date_hint === 'string' && raw.date_hint.trim() ? raw.date_hint.trim() : undefined,
  }
}

function normalizeDraft(raw: Record<string, unknown> | null | undefined): WardDailyNoteDraft | null {
  if (!raw) return null
  const draftText = String(raw.draft_text || '')
  const paragraphs = Array.isArray(raw.paragraphs) ? (raw.paragraphs as WardDailyNoteParagraph[]) : []
  if (!raw.draft_id && !draftText && !paragraphs.length) return null
  const rawCites = Array.isArray(raw.citations) ? (raw.citations as Record<string, unknown>[]) : []
  const rawPlans = Array.isArray(raw.extracted_plans) ? (raw.extracted_plans as Record<string, unknown>[]) : []
  return {
    draft_id: String(raw.draft_id || 'draft-local'),
    note_type: raw.note_type === 'senior_round' ? 'senior_round' : 'daily_course',
    note_date: String(raw.note_date || ''),
    revision: typeof raw.revision === 'number' && raw.revision > 0 ? raw.revision : 1,
    catalog_version: typeof raw.catalog_version === 'string' && raw.catalog_version ? raw.catalog_version : undefined,
    selected_source_ids: Array.isArray(raw.selected_source_ids) ? (raw.selected_source_ids as string[]) : [],
    doctor_supplement: String(raw.doctor_supplement || ''),
    senior_round_fact: (raw.senior_round_fact as WardDailyNoteDraft['senior_round_fact']) ?? null,
    draft_title: String(raw.draft_title || raw.title || ''),
    draft_text: draftText,
    paragraphs,
    citations: rawCites.map((c, idx) => normalizeCitation(c, idx)),
    extracted_plans: rawPlans.map(normalizeExtractedPlan),
    quality_checks: normalizeQualityChecks(raw.quality_checks),
    model_info: (raw.model_info as Record<string, unknown> | null) ?? null,
    updated_at: raw.updated_at ? String(raw.updated_at) : undefined,
  }
}

function normalizeTodoItem(raw: Record<string, unknown>): WardTodoItem {
  const rawBucket = String(raw.due_bucket || raw.bucket || 'today')
  const dueBucket: WardTodoItem['due_bucket'] =
    rawBucket === 'done'
      ? 'done'
      : rawBucket === 'overdue'
        ? 'overdue'
        : rawBucket === 'tomorrow' || rawBucket === 'upcoming'
          ? 'tomorrow'
          : 'today'
  return {
    todo_id: String(raw.todo_id || ''),
    institute_id: String(raw.institute_id || ''),
    patient_id: String(raw.patient_id || ''),
    visit_id: String(raw.visit_id || ''),
    patient_name: raw.patient_name ? String(raw.patient_name) : undefined,
    bed_no: raw.bed_no ? String(raw.bed_no) : undefined,
    category: (String(raw.category || 'memo') as WardTodoCategory),
    source_type: (String(raw.source_type || 'manual') as WardTodoSourceType),
    content: String(raw.content || ''),
    due_date: String(raw.due_date || ''),
    due_bucket: dueBucket,
    status: (String(raw.status || 'open') as WardTodoStatus),
    completed_at: raw.completed_at ? String(raw.completed_at) : null,
    created_at: String(raw.created_at || ''),
    updated_at: String(raw.updated_at || ''),
  }
}

function normalizeRosterPatient(raw: Record<string, unknown>): WardRosterPatient {
  return {
    institute_id: String(raw.institute_id || ''),
    patient_id: String(raw.patient_id || ''),
    visit_id: String(raw.visit_id || ''),
    name: String(raw.name || ''),
    sex: String(raw.sex || ''),
    age: (raw.age as string | number | null) ?? null,
    department: String(raw.department || ''),
    bed_no: String(raw.bed_no || ''),
    diagnosis: String(raw.diagnosis || raw.main_diagnosis || ''),
    admission_date: raw.admission_date ? String(raw.admission_date) : raw.admission_datetime ? String(raw.admission_datetime) : undefined,
    admission_days: typeof raw.admission_days === 'number' ? raw.admission_days : null,
    post_op_days: typeof raw.post_op_days === 'number' ? raw.post_op_days : null,
    is_starred: Boolean(raw.is_starred),
    is_priority: Boolean(raw.is_priority),
    personal_memo: String(raw.personal_memo || ''),
    shift_handover_note: String(raw.shift_handover_note || ''),
    shift_included: Boolean(raw.shift_included),
    shift_sort_order: typeof raw.shift_sort_order === 'number' ? raw.shift_sort_order : 1000,
    last_viewed_at: raw.last_viewed_at ? String(raw.last_viewed_at) : null,
    has_unread: typeof raw.has_unread === 'boolean' ? raw.has_unread : Boolean(raw.has_new_dynamics),
    new_report_count: typeof raw.new_report_count === 'number' ? raw.new_report_count : null,
    new_consultation_count: typeof raw.new_consultation_count === 'number' ? raw.new_consultation_count : null,
    new_critical_count: typeof raw.new_critical_count === 'number' ? raw.new_critical_count : null,
    late_sync_count: typeof raw.late_sync_count === 'number' ? raw.late_sync_count : 0,
    latest_clinical_time: raw.latest_clinical_time ? String(raw.latest_clinical_time) : raw.latest_data_time ? String(raw.latest_data_time) : null,
    latest_sync_time: raw.latest_sync_time ? String(raw.latest_sync_time) : null,
    open_todo_count: typeof raw.open_todo_count === 'number' ? raw.open_todo_count : 0,
    highlight_summary: raw.highlight_summary ? String(raw.highlight_summary) : undefined,
  }
}

export async function fetchWardRoster(
  payload: WardRosterRequest = {},
  options: { signal?: AbortSignal } = {},
): Promise<WardRosterResponse> {
  const sourceId = payload.clinical_source_id || getActiveWardClinicalSourceId()
  const filterParam = payload.filter === 'has_new' ? 'has_dynamics' : payload.filter ?? 'all'
  try {
    const response = await apiClient.post(
      `${WARD_ASSISTANT_API_BASE}/roster`,
      {
        window: payload.window ?? 'since_last',
        ...(payload.custom_since ? { custom_since: payload.custom_since } : {}),
        sort: payload.sort ?? 'priority',
        filter: filterParam,
        q: payload.q ?? '',
        clinical_source_id: sourceId,
      },
      buildConfig({ signal: options.signal, timeout: PATIENT_PANORAMA_SKELETON_TIMEOUT_MS }, sourceId),
    )
    const raw = unwrapData<Record<string, unknown>>(response.data, '读取管床速览失败')
    const rawList = Array.isArray(raw.patients)
      ? (raw.patients as Record<string, unknown>[])
      : Array.isArray(raw.items)
        ? (raw.items as Record<string, unknown>[])
        : []
    const sum = (raw.summary && typeof raw.summary === 'object' ? raw.summary : {}) as Record<string, unknown>
    const ma = (raw.metric_availability && typeof raw.metric_availability === 'object'
      ? raw.metric_availability
      : {}) as Record<string, unknown>
    return {
      scope_title: String(raw.scope_title || '在院患者速览'),
      clinical_source_id: String(raw.clinical_source_id || sourceId),
      window: (String(raw.window || 'since_last') as WardWindowKind),
      window_start: raw.window_start ? String(raw.window_start) : null,
      window_end: raw.window_end ? String(raw.window_end) : null,
      last_viewed_at: raw.last_viewed_at ? String(raw.last_viewed_at) : null,
      data_updated_at: String(raw.data_updated_at || raw.window_end || ''),
      signal_status: (String(raw.signal_status || 'ok') as WardSignalStatus),
      unavailable_sources: Array.isArray(raw.unavailable_sources) ? (raw.unavailable_sources as string[]) : [],
      source_status: Array.isArray(raw.source_status) ? (raw.source_status as WardSourceStatusItem[]) : undefined,
      metric_availability: {
        new_report: Boolean(ma.new_report),
        new_consultation: Boolean(ma.new_consultation),
        new_critical: Boolean(ma.new_critical),
        post_op: Boolean(ma.post_op),
        admission: typeof ma.admission === 'boolean' ? ma.admission : undefined,
      },
      summary: {
        new_report_count:
          typeof sum.new_report_count === 'number'
            ? sum.new_report_count
            : typeof sum.new_report_total === 'number'
              ? sum.new_report_total
              : null,
        new_consultation_count:
          typeof sum.new_consultation_count === 'number'
            ? sum.new_consultation_count
            : typeof sum.new_consultation_total === 'number'
              ? sum.new_consultation_total
              : null,
        new_critical_count:
          typeof sum.new_critical_count === 'number'
            ? sum.new_critical_count
            : typeof sum.new_critical_total === 'number'
              ? sum.new_critical_total
              : null,
        post_op_count:
          typeof sum.post_op_count === 'number'
            ? sum.post_op_count
            : typeof sum.post_op_patients === 'number'
              ? sum.post_op_patients
              : null,
        total_inpatients: typeof sum.total_inpatients === 'number' ? sum.total_inpatients : rawList.length,
        starred_count: typeof sum.starred_count === 'number' ? sum.starred_count : 0,
      },
      truncated: Boolean(raw.truncated),
      total_authorized: typeof raw.total_authorized === 'number' ? raw.total_authorized : rawList.length,
      cap: typeof raw.cap === 'number' ? raw.cap : 200,
      roster_coverage_status: typeof raw.roster_coverage_status === 'string' ? raw.roster_coverage_status : 'ok',
      roster_coverage_notice: typeof raw.roster_coverage_notice === 'string' ? raw.roster_coverage_notice : '',
      patients: rawList.map(normalizeRosterPatient),
    }
  } catch (error) {
    throwMappedError(error, '读取管床速览失败，请稍后重试')
  }
}

export async function markWardViewed(
  payload: WardWatermarkRequest = {},
): Promise<WardWatermarkResponse> {
  const sourceId = payload.clinical_source_id || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.post(
      `${WARD_ASSISTANT_API_BASE}/watermark/mark-viewed`,
      {
        scope: payload.scope ?? (payload.visit_id ? 'case' : 'global'),
        institute_id: payload.institute_id ?? '',
        patient_id: payload.patient_id ?? '',
        visit_id: payload.visit_id ?? '',
        clinical_source_id: sourceId,
      },
      buildConfig({}, sourceId),
    )
    return unwrapData<WardWatermarkResponse>(response.data, '标记已看失败')
  } catch (error) {
    throwMappedError(error, '标记已看失败')
  }
}

export async function fetchWardCaseDynamics(
  caseRef: WardCaseRef,
  options: { window?: WardWindowKind; signal?: AbortSignal; clinicalSourceId?: string } = {},
): Promise<WardCaseDynamicsResponse> {
  const sourceId = options.clinicalSourceId || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.post(
      `${WARD_ASSISTANT_API_BASE}/cases/dynamics`,
      {
        institute_id: caseRef.institute_id,
        patient_id: caseRef.patient_id,
        visit_id: caseRef.visit_id,
        window: options.window ?? 'since_last',
        clinical_source_id: sourceId,
      },
      buildConfig({ signal: options.signal, timeout: PATIENT_PANORAMA_SKELETON_TIMEOUT_MS }, sourceId),
    )
    const raw = unwrapData<Record<string, unknown>>(response.data, '读取患者新动态失败')
    const rawItems = Array.isArray(raw.items) ? (raw.items as Record<string, unknown>[]) : []
    const items: WardCaseDynamicItem[] = rawItems.map((it, idx) => {
      const cat = String(it.category || it.kind || 'other')
      const kind: WardCaseDynamicItem['kind'] =
        cat === 'critical'
          ? 'critical'
          : cat === 'consultation' || cat === 'consult'
            ? 'consult'
            : cat === 'lab' || cat === 'exam' || cat === 'pathology' || cat === 'report'
              ? 'report'
              : 'other'
      const severity: WardCaseDynamicItem['severity'] =
        typeof it.severity === 'string'
          ? (it.severity as WardCaseDynamicItem['severity'])
          : it.is_critical || kind === 'critical'
            ? 'danger'
            : it.is_late_sync
              ? 'warning'
              : it.is_abnormal
                ? 'info'
                : 'neutral'
      return {
        dynamic_id: String(it.dynamic_id || `${cat}-${it.document_id || idx}-${idx}`),
        kind,
        category_label: String(it.category_label || it.source_label || cat),
        title: String(it.title || ''),
        summary: String(it.summary || ''),
        clinical_time: String(it.clinical_time || ''),
        sync_time: it.sync_time ? String(it.sync_time) : null,
        is_late_sync: Boolean(it.is_late_sync),
        is_revised: Boolean(it.is_revised),
        severity,
        document_id: it.document_id ? String(it.document_id) : undefined,
        table: it.table ? String(it.table) : it.source_table ? String(it.source_table) : undefined,
      }
    })
    return {
      case_ref: (raw.case_ref as WardCaseRef) || {
        institute_id: String(raw.institute_id || caseRef.institute_id),
        patient_id: String(raw.patient_id || caseRef.patient_id),
        visit_id: String(raw.visit_id || caseRef.visit_id),
      },
      window: (String(raw.window || options.window || 'since_last') as WardWindowKind),
      window_start: raw.window_start ? String(raw.window_start) : null,
      window_end: raw.window_end ? String(raw.window_end) : null,
      signal_status: (String(raw.signal_status || 'ok') as WardSignalStatus),
      unavailable_sources: Array.isArray(raw.unavailable_sources) ? (raw.unavailable_sources as string[]) : [],
      source_status: Array.isArray(raw.source_status) ? (raw.source_status as WardSourceStatusItem[]) : [],
      items,
    }
  } catch (error) {
    throwMappedError(error, '读取患者新动态失败')
  }
}

export async function updateWardPatientState(
  payload: WardPatientStateUpdateRequest,
): Promise<WardPatientStateResponse> {
  const sourceId = payload.clinical_source_id || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.put(
      `${WARD_ASSISTANT_API_BASE}/cases/state`,
      { ...payload, clinical_source_id: sourceId },
      buildConfig({}, sourceId),
    )
    return unwrapData<WardPatientStateResponse>(response.data, '保存患者个人工作态失败')
  } catch (error) {
    throwMappedError(error, '保存患者个人工作态失败')
  }
}

export async function updateWardHandoverOrder(
  items: readonly WardHandoverOrderItem[],
  clinicalSourceId?: string,
): Promise<{ updated: number }> {
  const sourceId = clinicalSourceId || getActiveWardClinicalSourceId()
  const CHUNK_SIZE = 200
  let totalUpdated = 0
  try {
    if (items.length === 0) {
      return { updated: 0 }
    }
    for (let offset = 0; offset < items.length; offset += CHUNK_SIZE) {
      const slice = items.slice(offset, offset + CHUNK_SIZE)
      const response = await apiClient.put(
        `${WARD_ASSISTANT_API_BASE}/handover/order`,
        { items: slice, clear_unlisted: false, clinical_source_id: sourceId },
        buildConfig({}, sourceId),
      )
      const raw = unwrapData<Record<string, unknown>>(response.data, '保存值班交班顺序失败')
      totalUpdated +=
        typeof raw.updated === 'number'
          ? raw.updated
          : typeof raw.total === 'number'
            ? raw.total
            : slice.length
    }
    return { updated: totalUpdated }
  } catch (error) {
    throwMappedError(error, '保存值班交班顺序失败')
  }
}

export async function fetchWardTodos(
  options: { signal?: AbortSignal; clinicalSourceId?: string } = {},
): Promise<WardTodoListResponse> {
  const sourceId = options.clinicalSourceId || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.get(
      `${WARD_ASSISTANT_API_BASE}/todos`,
      buildConfig({ signal: options.signal, params: { source_id: sourceId } }, sourceId),
    )
    const raw = unwrapData<Record<string, unknown>>(response.data, '读取个人待办失败')
    const rawCounts = (raw.counts && typeof raw.counts === 'object' ? raw.counts : {}) as Record<string, unknown>
    const rawItems = Array.isArray(raw.items) ? (raw.items as Record<string, unknown>[]) : []
    const hospitalToday = String(raw.hospital_today || raw.today || '')
    if (/^\d{4}-\d{2}-\d{2}$/.test(hospitalToday)) cachedHospitalToday = hospitalToday
    return {
      hospital_today: hospitalToday,
      counts: {
        open_all: typeof rawCounts.open_all === 'number' ? rawCounts.open_all : 0,
        overdue: typeof rawCounts.overdue === 'number' ? rawCounts.overdue : 0,
        today: typeof rawCounts.today === 'number' ? rawCounts.today : 0,
        tomorrow:
          (typeof rawCounts.tomorrow === 'number' ? rawCounts.tomorrow : 0) +
          (typeof rawCounts.upcoming === 'number' ? rawCounts.upcoming : 0),
        done: typeof rawCounts.done === 'number' ? rawCounts.done : 0,
      },
      items: rawItems.map(normalizeTodoItem),
    }
  } catch (error) {
    throwMappedError(error, '读取个人待办失败')
  }
}

export async function createWardTodos(
  items: readonly WardTodoCreateInput[],
  clinicalSourceId?: string,
): Promise<{ items: WardTodoItem[]; created_count: number; skipped_duplicate_count: number }> {
  const sourceId = clinicalSourceId || getActiveWardClinicalSourceId()
  const sanitized = items.map((item) => {
    const resolvedDue =
      item.due_date ||
      (item.due_preset === 'tomorrow'
        ? resolveHospitalDateOffset(1)
        : item.due_preset === 'today'
          ? resolveHospitalDateOffset(0)
          : undefined)
    return {
      institute_id: item.institute_id,
      patient_id: item.patient_id,
      visit_id: item.visit_id,
      content: item.content,
      category: item.category,
      source_type: item.source_type ?? 'manual',
      ...(resolvedDue ? { due_date: resolvedDue } : {}),
      ...(item.source_ref_hash ? { source_ref_hash: item.source_ref_hash } : {}),
    }
  })
  try {
    const response = await apiClient.post(
      `${WARD_ASSISTANT_API_BASE}/todos`,
      { items: sanitized, clinical_source_id: sourceId },
      buildConfig({}, sourceId),
    )
    const raw = unwrapData<Record<string, unknown>>(response.data, '创建待办失败')
    const rawCreated = Array.isArray(raw.items)
      ? (raw.items as Record<string, unknown>[])
      : Array.isArray(raw.created)
        ? (raw.created as Record<string, unknown>[])
        : []
    return {
      items: rawCreated.map(normalizeTodoItem),
      created_count: typeof raw.created_count === 'number' ? raw.created_count : rawCreated.length,
      skipped_duplicate_count:
        typeof raw.skipped_duplicate_count === 'number'
          ? raw.skipped_duplicate_count
          : typeof raw.skipped_count === 'number'
            ? raw.skipped_count
            : 0,
    }
  } catch (error) {
    throwMappedError(error, '创建待办失败')
  }
}

export async function patchWardTodo(
  todoId: string,
  payload: WardTodoPatchRequest,
): Promise<WardTodoItem> {
  const sourceId = payload.clinical_source_id || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.patch(
      `${WARD_ASSISTANT_API_BASE}/todos/${encodeURIComponent(todoId)}`,
      { ...payload, clinical_source_id: sourceId },
      buildConfig({}, sourceId),
    )
    return normalizeTodoItem(unwrapData<Record<string, unknown>>(response.data, '更新待办失败'))
  } catch (error) {
    throwMappedError(error, '更新待办失败')
  }
}

export async function deleteWardTodo(
  todoId: string,
  clinicalSourceId?: string,
): Promise<{ deleted: boolean; todo_id: string }> {
  const sourceId = clinicalSourceId || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.delete(
      `${WARD_ASSISTANT_API_BASE}/todos/${encodeURIComponent(todoId)}`,
      buildConfig({ params: { source_id: sourceId } }, sourceId),
    )
    return unwrapData<{ deleted: boolean; todo_id: string }>(response.data, '删除待办失败')
  } catch (error) {
    throwMappedError(error, '删除待办失败')
  }
}

export async function prepareWardDailyNote(
  payload: WardCaseRef & {
    note_type: WardDailyNoteType
    note_date?: string
    clinical_source_id?: string
  },
  options: { signal?: AbortSignal } = {},
): Promise<WardDailyNotePrepareResponse> {
  const sourceId = payload.clinical_source_id || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.post(
      `${WARD_ASSISTANT_API_BASE}/daily-note/prepare`,
      { ...payload, clinical_source_id: sourceId },
      buildConfig({ signal: options.signal, timeout: PATIENT_PANORAMA_SKELETON_TIMEOUT_MS }, sourceId),
    )
    const raw = unwrapData<Record<string, unknown>>(response.data, '读取病程取材失败')
    const rawSources = Array.isArray(raw.sources) ? (raw.sources as Record<string, unknown>[]) : []
    const sources: WardDailyNoteSourceItem[] = rawSources.map((s, idx) => {
      const displayIndex =
        typeof s.display_index === 'number'
          ? s.display_index
          : typeof s.citation_index === 'number'
            ? s.citation_index
            : idx + 1
      const displayLabel =
        typeof s.display_label === 'string' && s.display_label.trim()
          ? s.display_label.trim()
          : undefined
      return {
        source_id: String(s.source_id || `S${idx + 1}`),
        citation_index: typeof s.citation_index === 'number' ? s.citation_index : displayIndex,
        display_index: displayIndex,
        display_label: displayLabel,
        category: String(s.category || 'note'),
        category_label: String(s.category_label || ''),
        title: String(s.title || ''),
        snippet: String(s.snippet || s.summary || s.excerpt || s.title || ''),
        time: String(s.time || s.event_time || ''),
        sync_time: s.sync_time ? String(s.sync_time) : null,
        is_late_sync: Boolean(s.is_late_sync),
        table: String(s.table || ''),
        document_id: s.document_id ? String(s.document_id) : undefined,
        default_selected:
          typeof s.default_selected === 'boolean'
            ? s.default_selected
            : typeof s.selected_by_default === 'boolean'
              ? s.selected_by_default
              : true,
      }
    })
    const rawSenior = (raw.senior_round_availability && typeof raw.senior_round_availability === 'object'
      ? raw.senior_round_availability
      : {}) as Record<string, unknown>
    return {
      case_ref: (raw.case_ref as WardCaseRef) || (raw.case as WardCaseRef) || payload,
      note_type: raw.note_type === 'senior_round' ? 'senior_round' : 'daily_course',
      note_date: String(raw.note_date || ''),
      catalog_version: typeof raw.catalog_version === 'string' ? raw.catalog_version : '',
      has_structured_vitals: Boolean(raw.has_structured_vitals),
      sources,
      senior_round_availability: {
        found: Boolean(rawSenior.found),
        physician_name: String(rawSenior.physician_name || ''),
        physician_title: String(rawSenior.physician_title || ''),
        record_time: String(rawSenior.record_time || ''),
        excerpt: String(rawSenior.excerpt || ''),
        document_id: rawSenior.document_id ? String(rawSenior.document_id) : undefined,
      },
      draft: normalizeDraft((raw.draft || raw.existing_draft) as Record<string, unknown> | null | undefined),
      yesterday_plan_summary: Array.isArray(raw.yesterday_plan_summary)
        ? (raw.yesterday_plan_summary as WardDailyNotePrepareResponse['yesterday_plan_summary'])
        : undefined,
    }
  } catch (error) {
    throwMappedError(error, '读取病程取材失败')
  }
}

export async function generateWardDailyNote(
  payload: WardDailyNoteGenerateRequest,
  options: { signal?: AbortSignal } = {},
): Promise<WardDailyNoteDraft> {
  const sourceId = payload.clinical_source_id || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.post(
      `${WARD_ASSISTANT_API_BASE}/daily-note/generate`,
      { ...payload, clinical_source_id: sourceId },
      buildConfig({ signal: options.signal, timeout: DISCHARGE_RECORD_TIMEOUT_MS }, sourceId),
    )
    const raw = unwrapData<Record<string, unknown>>(response.data, '生成今日病程失败')
    const normalized = normalizeDraft(raw)
    if (!normalized) throw new WardAssistantApiError('模型未返回有效病程草稿', 502)
    return normalized
  } catch (error) {
    throwMappedError(error, '生成今日病程失败，请稍后重试')
  }
}

export async function rewriteWardDailyNote(
  payload: WardDailyNoteRewriteRequest,
  options: { signal?: AbortSignal } = {},
): Promise<WardDailyNoteDraft> {
  const sourceId = payload.clinical_source_id || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.post(
      `${WARD_ASSISTANT_API_BASE}/daily-note/rewrite`,
      { ...payload, rewrite_style: payload.action, clinical_source_id: sourceId },
      buildConfig({ signal: options.signal, timeout: DISCHARGE_RECORD_TIMEOUT_MS }, sourceId),
    )
    const raw = unwrapData<Record<string, unknown>>(response.data, '局部改写失败')
    const normalized = normalizeDraft(raw)
    if (!normalized) throw new WardAssistantApiError('改写未返回有效病程草稿', 502)
    return normalized
  } catch (error) {
    throwMappedError(error, '局部改写失败，请稍后重试')
  }
}

export async function saveWardDailyNoteDraft(
  payload: WardDailyNoteSaveDraftRequest,
): Promise<WardDailyNoteDraft> {
  const sourceId = payload.clinical_source_id || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.put(
      `${WARD_ASSISTANT_API_BASE}/daily-note/draft`,
      { ...payload, clinical_source_id: sourceId },
      buildConfig({}, sourceId),
    )
    const raw = unwrapData<Record<string, unknown>>(response.data, '保存病程草稿失败')
    const normalized = normalizeDraft(raw)
    if (!normalized) throw new WardAssistantApiError('保存病程草稿响应异常', 500)
    return normalized
  } catch (error) {
    throwMappedError(error, '保存病程草稿失败')
  }
}

export async function fetchMorningWorklist(
  payload: {
    window?: WardWindowKind
    sort?: WardRosterSort
    starred_only?: boolean
    clinical_source_id?: string
  } = {},
  options: { signal?: AbortSignal } = {},
): Promise<WardMorningWorklistResponse> {
  const sourceId = payload.clinical_source_id || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.post(
      `${WARD_ASSISTANT_API_BASE}/worklists/morning`,
      {
        window: payload.window ?? 'since_last',
        sort: payload.sort ?? 'priority',
        starred_only: Boolean(payload.starred_only),
        clinical_source_id: sourceId,
      },
      buildConfig({ signal: options.signal, timeout: PATIENT_PANORAMA_SKELETON_TIMEOUT_MS }, sourceId),
    )
    const raw = unwrapData<Record<string, unknown>>(response.data, '生成早查房清单失败')
    const rawRows = Array.isArray(raw.rows)
      ? (raw.rows as Record<string, unknown>[])
      : Array.isArray(raw.items)
        ? (raw.items as Record<string, unknown>[])
        : []
    const ma = (raw.metric_availability && typeof raw.metric_availability === 'object'
      ? raw.metric_availability
      : {}) as Record<string, unknown>
    return {
      title: String(raw.title || '早查房工作清单'),
      generated_at: String(raw.generated_at || ''),
      signal_status: (String(raw.signal_status || 'ok') as WardSignalStatus),
      unavailable_sources: Array.isArray(raw.unavailable_sources) ? (raw.unavailable_sources as string[]) : [],
      metric_availability: {
        new_report: Boolean(ma.new_report),
        new_consultation: Boolean(ma.new_consultation),
        new_critical: Boolean(ma.new_critical),
        post_op: Boolean(ma.post_op),
      },
      blocked: Boolean(raw.blocked),
      blocked_reason: String(raw.blocked_reason || raw.block_reason || ''),
      truncated: Boolean(raw.truncated),
      total_authorized: typeof raw.total_authorized === 'number' ? raw.total_authorized : rawRows.length,
      cap: typeof raw.cap === 'number' ? raw.cap : 200,
      rows: rawRows.map((r) => {
        const rawLines = Array.isArray(r.focus_lines)
          ? (r.focus_lines as string[])
          : Array.isArray(r.lines)
            ? (r.lines as string[]).slice(1).map((s) => s.trim())
            : []
        const todos = Array.isArray(r.today_todos) ? r.today_todos : []
        return {
          institute_id: String(r.institute_id || ''),
          patient_id: String(r.patient_id || ''),
          visit_id: String(r.visit_id || ''),
          bed_no: String(r.bed_no || ''),
          name: String(r.name || ''),
          sex: String(r.sex || ''),
          age: (r.age as string | number | null) ?? null,
          diagnosis: String(r.diagnosis || r.main_diagnosis || ''),
          admission_days: typeof r.admission_days === 'number' ? r.admission_days : null,
          post_op_days: typeof r.post_op_days === 'number' ? r.post_op_days : null,
          is_starred: Boolean(r.is_starred),
          focus_lines: rawLines,
          has_critical:
            typeof r.has_critical === 'boolean'
              ? r.has_critical
              : typeof r.new_critical_count === 'number' && r.new_critical_count > 0,
          personal_memo: String(r.personal_memo || ''),
          open_todo_count: typeof r.open_todo_count === 'number' ? r.open_todo_count : todos.length,
        }
      }),
      plain_text: String(raw.plain_text || ''),
    }
  } catch (error) {
    throwMappedError(error, '生成早查房清单失败')
  }
}

export async function fetchSbarWorklist(
  payload: {
    window?: WardWindowKind
    include_all_starred?: boolean
    clinical_source_id?: string
  } = {},
  options: { signal?: AbortSignal } = {},
): Promise<WardSbarWorklistResponse> {
  const sourceId = payload.clinical_source_id || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.post(
      `${WARD_ASSISTANT_API_BASE}/worklists/sbar`,
      {
        window: payload.window ?? '24h',
        include_all_starred: payload.include_all_starred ?? true,
        clinical_source_id: sourceId,
      },
      buildConfig({ signal: options.signal, timeout: PATIENT_PANORAMA_SKELETON_TIMEOUT_MS }, sourceId),
    )
    const raw = unwrapData<Record<string, unknown>>(response.data, '生成值班交班清单失败')
    const rawItems = Array.isArray(raw.items) ? (raw.items as Record<string, unknown>[]) : []
    return {
      title: String(raw.title || '值班交班清单（SBAR）'),
      generated_at: String(raw.generated_at || ''),
      signal_status: (String(raw.signal_status || 'ok') as WardSignalStatus),
      unavailable_sources: Array.isArray(raw.unavailable_sources) ? (raw.unavailable_sources as string[]) : [],
      truncated: Boolean(raw.truncated),
      total_authorized: typeof raw.total_authorized === 'number' ? raw.total_authorized : rawItems.length,
      cap: typeof raw.cap === 'number' ? raw.cap : 200,
      items: rawItems.map((it) => {
        const rawOpenTodos = Array.isArray(it.open_todos)
          ? it.open_todos
          : Array.isArray(it.pending_todos)
            ? it.pending_todos
            : Array.isArray(it.todos)
              ? it.todos
              : null
        const openTodos = rawOpenTodos
          ? rawOpenTodos
              .map((td) =>
                typeof td === 'string'
                  ? td.trim()
                  : td && typeof td === 'object'
                    ? String((td as Record<string, unknown>).content || '').trim()
                    : '',
              )
              .filter(Boolean)
          : undefined
        return {
          institute_id: String(it.institute_id || ''),
          patient_id: String(it.patient_id || ''),
          visit_id: String(it.visit_id || ''),
          bed_no: String(it.bed_no || ''),
          name: String(it.name || ''),
          diagnosis: String(it.diagnosis || it.main_diagnosis || it.department || ''),
          admission_days: typeof it.admission_days === 'number' ? it.admission_days : null,
          post_op_days: typeof it.post_op_days === 'number' ? it.post_op_days : null,
          shift_included: Boolean(it.shift_included),
          shift_sort_order: typeof it.shift_sort_order === 'number' ? it.shift_sort_order : 1000,
          situation: String(it.situation || ''),
          background: String(it.background || ''),
          assessment: String(it.assessment || ''),
          recommendation: String(it.recommendation || ''),
          ...(openTodos ? { open_todos: openTodos } : {}),
        }
      }),
      plain_text: String(raw.plain_text || ''),
    }
  } catch (error) {
    throwMappedError(error, '生成值班交班清单失败')
  }
}

export async function fetchTomorrowWorklist(
  payload: {
    category?: WardTodoCategory | 'all'
    clinical_source_id?: string
  } = {},
  options: { signal?: AbortSignal } = {},
): Promise<WardTomorrowWorklistResponse> {
  const sourceId = payload.clinical_source_id || getActiveWardClinicalSourceId()
  try {
    const response = await apiClient.post(
      `${WARD_ASSISTANT_API_BASE}/worklists/tomorrow`,
      {
        categories: payload.category && payload.category !== 'all' ? [payload.category] : null,
        include_overdue: true,
        clinical_source_id: sourceId,
      },
      buildConfig({ signal: options.signal, timeout: PATIENT_PANORAMA_SKELETON_TIMEOUT_MS }, sourceId),
    )
    const raw = unwrapData<Record<string, unknown>>(response.data, '生成明日工作清单失败')
    const rawGroups = Array.isArray(raw.groups) ? (raw.groups as Record<string, unknown>[]) : []
    const groups: WardTomorrowWorklistGroup[] = rawGroups
      .map((g) => ({
        category: String(g.category || 'memo') as WardTodoCategory,
        category_label: String(g.category_label || g.label || ''),
        items: Array.isArray(g.items)
          ? (g.items as Record<string, unknown>[]).map(normalizeTodoItem)
          : [],
      }))
      .filter((g) => g.items.length > 0)
    const rawCandidates = Array.isArray(raw.candidates) ? (raw.candidates as Record<string, unknown>[]) : []
    const targetDate = String(raw.target_date || '')
    const candidates: WardTomorrowCandidateItem[] = rawCandidates
      .map((c, idx) => {
        const category = (String(c.category || 'review') as WardTodoCategory)
        return {
          candidate_id: String(c.candidate_id || c.id || `${category}-${c.visit_id || idx}-${idx}`),
          institute_id: String(c.institute_id || ''),
          patient_id: String(c.patient_id || ''),
          visit_id: String(c.visit_id || ''),
          patient_name: c.patient_name ? String(c.patient_name) : c.name ? String(c.name) : undefined,
          bed_no: c.bed_no ? String(c.bed_no) : undefined,
          category,
          category_label: String(c.category_label || WARD_TODO_CATEGORY_LABELS[category] || category),
          content: String(c.content || c.text || c.title || '').trim(),
          source_type: String(c.source_type || 'plan_tracking'),
          evidence_label: String(c.evidence_label || c.source_label || c.evidence || '系统识别候选'),
          due_date:
            typeof c.due_date === 'string' && c.due_date.trim()
              ? c.due_date.trim()
              : typeof c.suggested_due_date === 'string' && c.suggested_due_date.trim()
                ? c.suggested_due_date.trim()
                : targetDate || undefined,
          source_ref_hash: c.source_ref_hash ? String(c.source_ref_hash) : undefined,
          is_candidate: true as const,
        }
      })
      .filter((c) => Boolean(c.content && c.institute_id && c.patient_id && c.visit_id))
    return {
      title: String(raw.title || '明日工作清单'),
      target_date: targetDate,
      generated_at: String(raw.generated_at || ''),
      total_count: typeof raw.total_count === 'number' ? raw.total_count : groups.reduce((n, g) => n + g.items.length, 0),
      groups,
      candidates,
      plain_text: String(raw.plain_text || ''),
    }
  } catch (error) {
    throwMappedError(error, '生成明日工作清单失败')
  }
}

export function useWardAssistantHub(options: {
  clinicalSourceReady: Ref<boolean>
  isWorkspaceActive: Ref<boolean>
  caseKeyOf: (refObj: WardCaseRef) => string
  onToast: (message: string) => void
  api?: {
    fetchWardRoster?: typeof fetchWardRoster
    fetchWardTodos?: typeof fetchWardTodos
    markWardViewed?: typeof markWardViewed
    updateWardPatientState?: typeof updateWardPatientState
    createWardTodos?: typeof createWardTodos
    patchWardTodo?: typeof patchWardTodo
    deleteWardTodo?: typeof deleteWardTodo
  }
}) {
  const api = {
    fetchWardRoster: options.api?.fetchWardRoster ?? fetchWardRoster,
    fetchWardTodos: options.api?.fetchWardTodos ?? fetchWardTodos,
    markWardViewed: options.api?.markWardViewed ?? markWardViewed,
    updateWardPatientState: options.api?.updateWardPatientState ?? updateWardPatientState,
    createWardTodos: options.api?.createWardTodos ?? createWardTodos,
    patchWardTodo: options.api?.patchWardTodo ?? patchWardTodo,
    deleteWardTodo: options.api?.deleteWardTodo ?? deleteWardTodo,
  }
  const activeTopTab = ref<'roster' | 'todo' | 'worklists'>('roster')
  const activePatientTab = ref<'brief' | 'daily_note' | 'dynamics' | 'timeline'>('daily_note')
  const globalWindow = ref<WardWindowKind>('since_last')
  const rosterSort = ref<WardRosterSort>('priority')
  const rosterFilter = ref<WardRosterFilter>('all')
  const rosterSearch = ref('')
  const sourceRevision = ref(0)
  const rosterLoading = ref(false)
  const rosterError = ref('')
  const rosterPatients = ref<WardRosterPatient[]>([])
  const selectedRosterCaseKey = ref('')
  const markingViewed = ref(false)
  const rosterMeta = reactive<{
    signalStatus: WardSignalStatus
    unavailableSources: string[]
    dataUpdatedAt: string
    lastViewedAt: string | null
    truncated: boolean
    totalAuthorized: number
    cap: number
    rosterCoverageStatus: string
    rosterCoverageNotice: string
    metricAvailability: WardMetricAvailability
    summary: WardRosterSummary
  }>({
    signalStatus: 'ok',
    unavailableSources: [],
    dataUpdatedAt: '',
    lastViewedAt: null,
    truncated: false,
    totalAuthorized: 0,
    cap: 200,
    rosterCoverageStatus: 'ok',
    rosterCoverageNotice: '',
    metricAvailability: { ...DEFAULT_WARD_AVAILABILITY },
    summary: { ...DEFAULT_WARD_SUMMARY },
  })
  const todosLoading = ref(false)
  const todosError = ref('')
  const todoSubmitting = ref(false)
  const todoItems = ref<WardTodoItem[]>([])
  const todoCounts = ref<WardTodoCounts>({ ...DEFAULT_WARD_TODO_COUNTS })

  let rosterController: AbortController | null = null
  let todosController: AbortController | null = null
  let rosterSeq = 0
  let todosSeq = 0

  const selectedRosterPatient = computed<WardRosterPatient | null>(() => {
    if (!selectedRosterCaseKey.value || rosterError.value) return null
    const current = rosterPatients.value.find((p) => options.caseKeyOf(p) === selectedRosterCaseKey.value)
    if (!current || !matchesWardRoster(
      current, rosterSearch.value, rosterFilter.value, rosterMeta.signalStatus, rosterMeta.metricAvailability,
    )) return null
    return current
  })
  function toggleKpiFilter(kpi: WardKpiCardMeta) {
    if (kpi.loading || !kpi.available || rosterLoading.value) return
    rosterFilter.value = rosterFilter.value === kpi.filter ? 'all' : kpi.filter
    rosterSearch.value = ''
  }
  const selectedPatientTodoTexts = computed(() => {
    const p = selectedRosterPatient.value
    return p
      ? todoItems.value
          .filter(
            (t) =>
              t.status !== 'done' &&
              t.institute_id === p.institute_id &&
              t.patient_id === p.patient_id &&
              t.visit_id === p.visit_id,
          )
          .map((t) => t.content)
      : []
  })
  const lastViewedShort = computed(() => formatWardShortTime(rosterMeta.lastViewedAt))
  const rosterHasLoaded = ref(false)
  const kpiCards = computed(() =>
    buildWardKpiCards(
      rosterMeta.signalStatus,
      rosterMeta.metricAvailability,
      rosterMeta.summary,
      !rosterHasLoaded.value,
    ),
  )
  const bannerStatusClass = computed(() => {
    if (!rosterHasLoaded.value) return ''
    if (rosterMeta.signalStatus === 'unavailable') return 'wa-banner--danger'
    if (
      rosterMeta.signalStatus === 'partial' ||
      rosterMeta.rosterCoverageStatus === 'registration_empty_with_admissions'
    ) {
      return 'wa-banner--warning'
    }
    return ''
  })
  const syncBannerMessage = computed(() => {
    if (!rosterHasLoaded.value) {
      return '正在加载在院患者与新动态…'
    }
    if (rosterMeta.signalStatus === 'unavailable') {
      return '临床数据查询失败，暂不可用不代表无异常，请重试。'
    }
    if (rosterMeta.rosterCoverageStatus === 'registration_empty_with_admissions') {
      return (
        rosterMeta.rosterCoverageNotice ||
        '当前数据源在院登记表为空，但存在入院记录数据；在院名单未完整覆盖，不可据此判定为 0 名在院患者。'
      )
    }
    if (rosterMeta.signalStatus === 'partial') {
      return `部分来源不可用（${rosterMeta.unavailableSources.join('、') || '部分临床来源'}）；请核对原始记录。`
    }
    const timePart = rosterMeta.dataUpdatedAt
      ? `同步至 ${formatWardShortTime(rosterMeta.dataUpdatedAt)}`
      : '临床数据已联通'
    return `${timePart} · 在院 ${rosterMeta.totalAuthorized} 人`
  })

  const loadedClinicalSourceId = ref(getActiveWardClinicalSourceId())

  function clearCaches() {
    rosterSeq += 1
    todosSeq += 1
    cachedHospitalToday = ''
    rosterController?.abort()
    todosController?.abort()
    rosterHasLoaded.value = false
    rosterPatients.value = []
    selectedRosterCaseKey.value = ''
    rosterFilter.value = 'all'
    rosterSearch.value = ''
    markingViewed.value = false
    rosterError.value = ''
    loadedClinicalSourceId.value = getActiveWardClinicalSourceId()
    Object.assign(rosterMeta, {
      signalStatus: 'ok' as WardSignalStatus,
      unavailableSources: [],
      dataUpdatedAt: '',
      lastViewedAt: null,
      truncated: false,
      totalAuthorized: 0,
      cap: 200,
      rosterCoverageStatus: 'ok',
      rosterCoverageNotice: '',
      metricAvailability: { ...DEFAULT_WARD_AVAILABILITY },
      summary: { ...DEFAULT_WARD_SUMMARY },
    })
    todoItems.value = []
    todosError.value = ''
    todoCounts.value = { ...DEFAULT_WARD_TODO_COUNTS }
    sourceRevision.value += 1
  }

  async function loadRoster() {
    if (!options.clinicalSourceReady.value || options.isWorkspaceActive.value) return
    const seq = ++rosterSeq
    const requestSourceId = getActiveWardClinicalSourceId()
    rosterController?.abort()
    const localController = new AbortController()
    rosterController = localController
    rosterLoading.value = true
    rosterError.value = ''
    try {
      const res = await api.fetchWardRoster(
        {
          window: globalWindow.value,
          sort: rosterSort.value,
          filter: 'all',
          q: '',
          clinical_source_id: requestSourceId,
        },
        { signal: localController.signal },
      )
      if (seq !== rosterSeq || localController.signal.aborted) return
      loadedClinicalSourceId.value = requestSourceId
      const firstLoad = !rosterHasLoaded.value
      rosterHasLoaded.value = true
      rosterPatients.value = Array.isArray(res.patients) ? res.patients : []
      Object.assign(rosterMeta, {
        signalStatus: res.signal_status || 'ok',
        unavailableSources: Array.isArray(res.unavailable_sources) ? res.unavailable_sources : [],
        dataUpdatedAt: res.data_updated_at || '',
        lastViewedAt: res.last_viewed_at ?? null,
        truncated: Boolean(res.truncated),
        totalAuthorized: res.total_authorized ?? rosterPatients.value.length,
        cap: res.cap ?? 200,
        rosterCoverageStatus: res.roster_coverage_status || 'ok',
        rosterCoverageNotice: res.roster_coverage_notice || '',
        metricAvailability: {
          new_report: Boolean(res.metric_availability?.new_report),
          new_consultation: Boolean(res.metric_availability?.new_consultation),
          new_critical: Boolean(res.metric_availability?.new_critical),
          post_op: Boolean(res.metric_availability?.post_op),
        },
        summary: {
          new_report_count: res.summary?.new_report_count ?? null,
          new_consultation_count: res.summary?.new_consultation_count ?? null,
          new_critical_count: res.summary?.new_critical_count ?? null,
          post_op_count: res.summary?.post_op_count ?? null,
          total_inpatients: res.summary?.total_inpatients ?? rosterPatients.value.length,
          starred_count: res.summary?.starred_count ?? 0,
        },
      })
      // 首次进入可展示第一床；后续若原患者已离开，不能静默改选其他人。
      if (firstLoad && activeTopTab.value === 'roster' && !selectedRosterCaseKey.value && rosterPatients.value[0]) {
        const [first] = sortWardRoster(rosterPatients.value, rosterSort.value, rosterMeta.metricAvailability)
        selectedRosterCaseKey.value = first ? options.caseKeyOf(first) : ''
      } else if (!rosterPatients.value.some((p) => options.caseKeyOf(p) === selectedRosterCaseKey.value)) {
        selectedRosterCaseKey.value = ''
      }
    } catch (err) {
      if (seq !== rosterSeq || localController.signal.aborted) return
      rosterHasLoaded.value = true
      rosterError.value =
        err instanceof WardAssistantApiError ? err.message : '读取管床速览失败，请稍后重试'
      Object.assign(rosterMeta, {
        signalStatus: 'unavailable' as WardSignalStatus,
        metricAvailability: {
          new_report: false,
          new_consultation: false,
          new_critical: false,
          post_op: false,
        },
        summary: {
          new_report_count: null,
          new_consultation_count: null,
          new_critical_count: null,
          post_op_count: null,
          total_inpatients: rosterPatients.value.length,
          starred_count: 0,
        },
      })
    } finally {
      if (seq === rosterSeq) rosterLoading.value = false
    }
  }

  async function loadTodos() {
    if (!options.clinicalSourceReady.value || options.isWorkspaceActive.value) return
    const seq = ++todosSeq
    todosController?.abort()
    const localController = new AbortController()
    todosController = localController
    todosLoading.value = true
    todosError.value = ''
    try {
      const res = await api.fetchWardTodos({ signal: localController.signal })
      if (seq !== todosSeq || localController.signal.aborted) return
      todoItems.value = Array.isArray(res.items) ? res.items : []
      todoCounts.value = {
        open_all: res.counts?.open_all ?? 0,
        overdue: res.counts?.overdue ?? 0,
        today: res.counts?.today ?? 0,
        tomorrow: res.counts?.tomorrow ?? 0,
        done: res.counts?.done ?? 0,
      }
    } catch (err) {
      if (seq !== todosSeq || localController.signal.aborted) return
      todosError.value = err instanceof WardAssistantApiError ? err.message : '读取个人待办失败'
    } finally {
      if (seq === todosSeq) todosLoading.value = false
    }
  }

  function loadRosterAndTodos() {
    void loadRoster()
    void loadTodos()
  }

  function setGlobalWindow(nextWindow: WardWindowKind) {
    if (globalWindow.value !== nextWindow) {
      globalWindow.value = nextWindow
      void loadRoster()
    }
  }

  async function handleMarkAllViewed() {
    const reqRev = sourceRevision.value
    markingViewed.value = true
    try {
      const res = await api.markWardViewed({ scope: 'global' })
      if (sourceRevision.value !== reqRev) return
      rosterMeta.lastViewedAt = res.last_viewed_at
      rosterPatients.value = rosterPatients.value.map((p) => ({ ...p, has_unread: false }))
      options.onToast('全部已标为已看，待办状态不变')
      if (globalWindow.value === 'since_last') void loadRoster()
    } catch (err) {
      if (sourceRevision.value !== reqRev) return
      options.onToast(err instanceof WardAssistantApiError ? err.message : '标记已看失败')
    } finally {
      if (sourceRevision.value === reqRev) markingViewed.value = false
    }
  }

  function handleSelectRosterPatient(patient: WardRosterPatient) {
    selectedRosterCaseKey.value = options.caseKeyOf(patient)
  }

  async function markSelectedViewed() {
    const patient = selectedRosterPatient.value
    if (!patient?.has_unread || markingViewed.value || rosterLoading.value) return
    const reqRev = sourceRevision.value
    markingViewed.value = true
    try {
      await api.markWardViewed({
        scope: 'case',
        clinical_source_id: loadedClinicalSourceId.value,
        institute_id: patient.institute_id,
        patient_id: patient.patient_id,
        visit_id: patient.visit_id,
      })
      if (sourceRevision.value === reqRev) patient.has_unread = false
    } catch (err) {
      if (sourceRevision.value !== reqRev) return
      options.onToast(err instanceof WardAssistantApiError ? err.message : '标记已看失败，请重试')
    } finally {
      if (sourceRevision.value === reqRev) markingViewed.value = false
    }
  }

  async function handleToggleRosterStar(patient: WardRosterPatient) {
    const reqRev = sourceRevision.value
    const next = !patient.is_starred
    patient.is_starred = next
    try {
      await api.updateWardPatientState({
        institute_id: patient.institute_id,
        patient_id: patient.patient_id,
        visit_id: patient.visit_id,
        is_starred: next,
      })
      if (sourceRevision.value !== reqRev) return
      options.onToast(next ? `已重点星标 ${patient.name}` : `已取消星标 ${patient.name}`)
    } catch (err) {
      if (sourceRevision.value !== reqRev) return
      patient.is_starred = !next
      options.onToast(err instanceof WardAssistantApiError ? err.message : '保存星标状态失败')
    }
  }

  async function handleSavePersonalMemo(payload: { patient: WardRosterPatient; memo: string }) {
    const reqRev = sourceRevision.value
    try {
      await api.updateWardPatientState({
        institute_id: payload.patient.institute_id,
        patient_id: payload.patient.patient_id,
        visit_id: payload.patient.visit_id,
        personal_memo: payload.memo,
      })
      if (sourceRevision.value !== reqRev) return
      payload.patient.personal_memo = payload.memo
      options.onToast('个人备忘已保存（仅本人可见）')
    } catch (err) {
      if (sourceRevision.value !== reqRev) return
      options.onToast(err instanceof WardAssistantApiError ? err.message : '保存个人备忘失败')
    }
  }

  async function runTodoMutation(
    action: () => Promise<unknown>,
    okMsg: string,
    errMsg: string,
    refreshRoster = false,
  ) {
    todoSubmitting.value = true
    try {
      await action()
      if (okMsg) options.onToast(okMsg)
      await loadTodos()
      if (refreshRoster) void loadRoster()
    } catch (err) {
      options.onToast(err instanceof WardAssistantApiError ? err.message : errMsg)
    } finally {
      todoSubmitting.value = false
    }
  }

  const handleCreateTodo = (payload: WardTodoCreateInput & { clinical_source_id?: string }) => {
    const activeSource = getActiveWardClinicalSourceId()
    const targetSource = payload.clinical_source_id || loadedClinicalSourceId.value || activeSource
    if (targetSource !== activeSource) {
      clearCaches()
      loadRosterAndTodos()
      options.onToast('临床数据源已切换，请重新选择患者后再添加待办')
      return Promise.resolve()
    }
    return runTodoMutation(
      () => api.createWardTodos([payload], targetSource),
      '已添加到我的待办',
      '添加待办失败',
      true,
    )
  }
  const handleToggleTodoDone = (todo: WardTodoItem) =>
    runTodoMutation(
      () => api.patchWardTodo(todo.todo_id, { status: todo.status === 'done' ? 'open' : 'done' }),
      '',
      '更新待办状态失败',
      true,
    )
  const handleDeferTodo = (todo: WardTodoItem) =>
    runTodoMutation(
      () => api.patchWardTodo(todo.todo_id, { defer_to_tomorrow: true }),
      '已顺延至明日工作清单',
      '延期待办失败',
    )
  const handleDeleteTodo = (todo: WardTodoItem) =>
    runTodoMutation(() => api.deleteWardTodo(todo.todo_id), '已删除待办', '删除待办失败', true)

  function handleJumpToPatient(caseRef: WardCaseRef) {
    rosterFilter.value = 'all'
    rosterSearch.value = ''
    selectedRosterCaseKey.value = options.caseKeyOf(caseRef)
    activeTopTab.value = 'roster'
    activePatientTab.value = 'daily_note'
  }

  function dispose() {
    rosterController?.abort()
    todosController?.abort()
  }

  return {
    activeTopTab,
    activePatientTab,
    globalWindow,
    rosterSort,
    rosterFilter,
    rosterSearch,
    sourceRevision,
    loadedClinicalSourceId,
    rosterLoading,
    rosterError,
    rosterPatients,
    selectedRosterCaseKey,
    markingViewed,
    rosterMeta,
    todosLoading,
    todosError,
    todoSubmitting,
    todoItems,
    todoCounts,
    selectedRosterPatient,
    selectedPatientTodoTexts,
    lastViewedShort,
    kpiCards,
    bannerStatusClass,
    syncBannerMessage,
    clearCaches,
    loadRoster,
    loadTodos,
    loadRosterAndTodos,
    setGlobalWindow,
    handleMarkAllViewed,
    markSelectedViewed,
    toggleKpiFilter,
    handleSelectRosterPatient,
    handleToggleRosterStar,
    handleSavePersonalMemo,
    handleCreateTodo,
    handleToggleTodoDone,
    handleDeferTodo,
    handleDeleteTodo,
    handleJumpToPatient,
    dispose,
  }
}

export function formatMdtModeText(mode: string): string {
  const map: Record<string, string> = {
    live: '在院实时',
    replay: '出院回放',
    post_discharge: '出院后复盘',
  }
  return map[mode] || mode
}

export function formatMdtStatusText(item: { status: string; pending_director?: boolean }): string {
  if (item.status === 'generating') return '生成中'
  if (item.status === 'failed') return '生成失败'
  if (item.status === 'reviewed') return '已审核'
  if (item.status === 'archived') return '已归档'
  return item.pending_director ? '待主任复签' : '草稿 · 待审核'
}

export function mdtStatusBadgeClass(status: string): string {
  if (status === 'reviewed') return 'mq-status--success'
  if (status === 'failed') return 'mq-status--danger'
  if (status === 'draft' || status === 'generating') return 'mq-status--info'
  return ''
}

export function formatIsoShortDate(raw?: string): string {
  const m = raw?.trim().match(/^(\d{4}-\d{2}-\d{2})/)
  return m ? m[1] : raw?.trim() || ''
}

export function useClinicalDocWorkspaceStore<TRecord, TDoc, TIdentity, TMdtVer, TMdtRegen>(deps: {
  activeIdentity: ComputedRef<WardCaseRef>
  activeCaseKey: ComputedRef<string>
  activeTool: ComputedRef<'mdt' | 'ward-round' | 'discharge'>
  isWorkspaceActive: ComputedRef<boolean>
  selectedRosterPatient: ComputedRef<WardRosterPatient | null>
  caseKeyOf: (refObj: WardCaseRef) => string
  recordKeyOf: (rec: TRecord) => string
  normalizeRecord: (raw: unknown) => TRecord
  isStarred: (caseKey: string) => boolean
  ensureClinicalSourceReady: () => Promise<void>
  clinicalSourceForUrl: (url: string) => string | undefined
  fetchWorkstationRaw: (
    url: string,
    params: Record<string, unknown>,
    config: { signal?: AbortSignal; skipErrorToast?: boolean },
  ) => Promise<{ data?: unknown }>
  loadCurrentRecord: (
    visitId: string,
    ids: { instituteId: string; patientId: string },
    includeDocs: boolean,
  ) => Promise<{ success: boolean; data?: { documents?: TDoc[] } & Record<string, unknown>; message?: string }>
  listMdtVersions: (caseRef: WardCaseRef) => Promise<{ materials?: TMdtVer[] }>
  isMdtPrepareError: (err: unknown) => err is Error
  clearCaseHandoffs: (nextCaseKey: string) => void
  workstationListUrl: string
  workstationPageSize: number
}) {
  const railOpen = ref(false)
  const railLoading = ref(false)
  const inpatientRailRecords = shallowRef<TRecord[]>([])
  let railController: AbortController | null = null
  const pendingMdtDiscussionPoints = ref<string[]>([])
  const forceOpenMdtSetupOnEntry = ref(false)

  const selectedRecordCache = shallowRef<{ caseKey: string; record: TRecord } | null>(null)
  const authorizedIdentityCache = shallowRef<{ caseKey: string; identity: TIdentity } | null>(null)
  const patientDocuments = shallowRef<TDoc[]>([])
  const loadedDocsCaseKey = ref('')
  const docsLoading = ref(false)
  const docsError = ref('')
  const docDrawerOpen = ref(false)
  const drawerOverrideIdentity = ref<WardCaseRef | null>(null)
  const drawerOverrideName = ref('')
  const pendingDocument = ref<{ documentId: string; documentType?: string } | null>(null)
  const docWorkbenchRef = ref<{
    focusDocumentById?: (documentId: string, documentType?: string) => Promise<boolean>
  } | null>(null)

  const mdtSetupOpen = ref(false)
  const mdtModalInstance = ref(0)
  const mdtRegeneration = shallowRef<TMdtRegen | undefined>(undefined)
  const activeMdtMaterialId = ref('')
  const mdtVersions = shallowRef<TMdtVer[]>([])
  const mdtVersionsLoading = ref(false)
  const mdtVersionsError = ref('')
  const mdtAutoOpenedForCase = ref('')
  let docsRequestSeq = 0
  let hydrateRequestSeq = 0
  let mdtVersionsRequestSeq = 0

  const sortedRailRecords = computed(() =>
    [...inpatientRailRecords.value].sort(
      (a, b) => Number(deps.isStarred(deps.recordKeyOf(b))) - Number(deps.isStarred(deps.recordKeyOf(a))),
    ),
  )

  const drawerTargetIdentity = computed<WardCaseRef>(() =>
    deps.isWorkspaceActive.value
      ? deps.activeIdentity.value
      : drawerOverrideIdentity.value ?? {
          institute_id: deps.selectedRosterPatient.value?.institute_id || '',
          patient_id: deps.selectedRosterPatient.value?.patient_id || '',
          visit_id: deps.selectedRosterPatient.value?.visit_id || '',
        },
  )
  const drawerTargetCaseKey = computed(() => deps.caseKeyOf(drawerTargetIdentity.value))

  function unwrapRawRecords(response: { data?: unknown }): unknown[] {
    const rawOuter = response?.data
    const payload = (
      rawOuter && typeof rawOuter === 'object' && 'data' in rawOuter
        ? (rawOuter as { data: unknown }).data
        : rawOuter
    ) as Record<string, unknown> | null
    if (Array.isArray(payload?.records)) return payload.records
    if (Array.isArray(payload?.items)) return payload.items
    return []
  }

  async function ensureRailRecordsLoaded(force = false) {
    if (!force && (inpatientRailRecords.value.length || railLoading.value)) return
    railController?.abort()
    const localController = new AbortController()
    railController = localController
    railLoading.value = true
    try {
      await deps.ensureClinicalSourceReady()
      if (localController.signal.aborted) return
      const params: Record<string, unknown> = {
        page: 1,
        page_size: 20,
        hospital_status: 'inpatient',
        qc_summary_mode: 'deferred',
      }
      const sourceId = deps.clinicalSourceForUrl(deps.workstationListUrl)
      if (sourceId) params.source_id = sourceId
      const response = await deps.fetchWorkstationRaw(deps.workstationListUrl, params, {
        signal: localController.signal,
        skipErrorToast: true,
      })
      if (localController.signal.aborted) return
      inpatientRailRecords.value = unwrapRawRecords(response)
        .map((item) => deps.normalizeRecord(item))
        .filter((rec) => Boolean(deps.recordKeyOf(rec)))
    } catch {
      // 静默降级
    } finally {
      if (railController === localController) railLoading.value = false
    }
  }

  async function hydratePatientHeaderIfNeeded(caseKey: string) {
    if (!caseKey || selectedRecordCache.value?.caseKey === caseKey) return
    const seq = ++hydrateRequestSeq
    const targetVisitId = deps.activeIdentity.value.visit_id
    try {
      await deps.ensureClinicalSourceReady()
      if (seq !== hydrateRequestSeq || deps.activeCaseKey.value !== caseKey) return
      const params: Record<string, unknown> = {
        keyword: targetVisitId,
        page: 1,
        page_size: deps.workstationPageSize,
        qc_summary_mode: 'deferred',
      }
      const sourceId = deps.clinicalSourceForUrl(deps.workstationListUrl)
      if (sourceId) params.source_id = sourceId
      const response = await deps.fetchWorkstationRaw(deps.workstationListUrl, params, {
        skipErrorToast: true,
      })
      if (seq !== hydrateRequestSeq || deps.activeCaseKey.value !== caseKey) return
      const matched = unwrapRawRecords(response)
        .map((entry) => deps.normalizeRecord(entry))
        .find((rec) => deps.recordKeyOf(rec) === caseKey)
      if (matched) selectedRecordCache.value = { caseKey, record: matched }
    } catch {
      // 页头补全失败不阻断底层生成面板
    }
  }

  async function loadDocumentsForCase(targetRef: WardCaseRef) {
    const caseKey = deps.caseKeyOf(targetRef)
    if (!caseKey || !targetRef.visit_id) return
    const seq = ++docsRequestSeq
    loadedDocsCaseKey.value = ''
    docsLoading.value = true
    docsError.value = ''
    try {
      const result = await deps.loadCurrentRecord(
        targetRef.visit_id,
        { instituteId: targetRef.institute_id, patientId: targetRef.patient_id },
        true,
      )
      if (seq !== docsRequestSeq || drawerTargetCaseKey.value !== caseKey) return
      if (result.success && result.data) {
        const returned = result.data
        const retInst = typeof returned.institute_id === 'string' ? returned.institute_id.trim() : ''
        const retPat = typeof returned.patient_id === 'string' ? returned.patient_id.trim() : ''
        const retVisit = typeof returned.visit_id === 'string' ? returned.visit_id.trim() : ''
        if (
          (retInst && retInst !== targetRef.institute_id) ||
          (retPat && retPat !== targetRef.patient_id) ||
          (retVisit && retVisit !== targetRef.visit_id)
        ) {
          patientDocuments.value = []
          loadedDocsCaseKey.value = ''
          docsError.value = '返回文书所属患者住院标识与当前选择不一致，已停止展示。'
          return
        }
        patientDocuments.value = Array.isArray(returned.documents) ? returned.documents : []
        loadedDocsCaseKey.value = caseKey
        if (pendingDocument.value && docDrawerOpen.value) {
          await nextTick()
          const target = pendingDocument.value
          pendingDocument.value = null
          await docWorkbenchRef.value?.focusDocumentById?.(target.documentId, target.documentType)
        }
      } else {
        patientDocuments.value = []
        loadedDocsCaseKey.value = ''
        docsError.value = result.message || '读取病历文书失败，请重试。'
      }
    } catch {
      if (seq !== docsRequestSeq || drawerTargetCaseKey.value !== caseKey) return
      patientDocuments.value = []
      loadedDocsCaseKey.value = ''
      docsError.value = '读取病历文书失败，请重试。'
    } finally {
      if (seq === docsRequestSeq) docsLoading.value = false
    }
  }

  async function openDocumentDrawer(payload?: { documentId: string; documentType?: string }) {
    const target = drawerTargetIdentity.value
    const targetKey = deps.caseKeyOf(target)
    if (!target.visit_id || !targetKey) return
    if (payload) pendingDocument.value = payload
    docDrawerOpen.value = true
    if (loadedDocsCaseKey.value !== targetKey || !patientDocuments.value.length) {
      await loadDocumentsForCase(target)
    }
    if (payload) {
      await nextTick()
      if (!docsLoading.value && docWorkbenchRef.value?.focusDocumentById) {
        const focused = await docWorkbenchRef.value.focusDocumentById(
          payload.documentId,
          payload.documentType,
        )
        if (focused) pendingDocument.value = null
      }
    }
  }

  async function loadMdtVersions() {
    const caseKey = deps.activeCaseKey.value
    if (!caseKey) return
    const seq = ++mdtVersionsRequestSeq
    mdtVersionsLoading.value = true
    mdtVersionsError.value = ''
    try {
      await deps.ensureClinicalSourceReady()
      if (seq !== mdtVersionsRequestSeq || deps.activeCaseKey.value !== caseKey) return
      const result = await deps.listMdtVersions({ ...deps.activeIdentity.value })
      if (seq !== mdtVersionsRequestSeq || deps.activeCaseKey.value !== caseKey) return
      mdtVersions.value = Array.isArray(result.materials) ? result.materials : []
    } catch (error) {
      if (seq !== mdtVersionsRequestSeq || deps.activeCaseKey.value !== caseKey) return
      mdtVersions.value = []
      mdtVersionsError.value = deps.isMdtPrepareError(error)
        ? error.message
        : '暂无法读取本次住院的 MDT 版本记录，请稍后重试。'
    } finally {
      if (seq === mdtVersionsRequestSeq) mdtVersionsLoading.value = false
    }
  }

  function openMdtSetup(regeneration?: TMdtRegen) {
    if (!deps.activeCaseKey.value) return
    mdtRegeneration.value = regeneration
    activeMdtMaterialId.value = ''
    mdtModalInstance.value += 1
    mdtSetupOpen.value = true
  }

  function handleMdtSetupOpenChange(nextOpen: boolean) {
    mdtSetupOpen.value = nextOpen
    if (!nextOpen) {
      mdtRegeneration.value = undefined
      pendingMdtDiscussionPoints.value = []
      if (deps.activeTool.value === 'mdt' && deps.activeCaseKey.value) void loadMdtVersions()
    }
  }

  function handleOpenMdtReview(materialId: string) {
    if (!materialId || !deps.activeCaseKey.value) return
    mdtSetupOpen.value = false
    mdtRegeneration.value = undefined
    activeMdtMaterialId.value = materialId
  }

  function clearDocumentsCache() {
    docsRequestSeq += 1
    patientDocuments.value = []
    loadedDocsCaseKey.value = ''
    docsLoading.value = false
    docsError.value = ''
    pendingDocument.value = null
  }

  function resetPatientScopedState(nextCaseKey: string) {
    docsRequestSeq += 1
    hydrateRequestSeq += 1
    mdtVersionsRequestSeq += 1
    patientDocuments.value = []
    loadedDocsCaseKey.value = ''
    docsLoading.value = false
    docsError.value = ''
    docDrawerOpen.value = false
    pendingDocument.value = null
    if (selectedRecordCache.value?.caseKey !== nextCaseKey) selectedRecordCache.value = null
    if (authorizedIdentityCache.value?.caseKey !== nextCaseKey) authorizedIdentityCache.value = null
    mdtSetupOpen.value = false
    mdtRegeneration.value = undefined
    activeMdtMaterialId.value = ''
    mdtVersions.value = []
    mdtVersionsLoading.value = false
    mdtVersionsError.value = ''
    mdtAutoOpenedForCase.value = ''
    pendingMdtDiscussionPoints.value = []
    deps.clearCaseHandoffs(nextCaseKey)
  }

  function dispose() {
    railController?.abort()
    docsRequestSeq += 1
    hydrateRequestSeq += 1
    mdtVersionsRequestSeq += 1
  }

  return {
    railOpen,
    railLoading,
    inpatientRailRecords,
    sortedRailRecords,
    pendingMdtDiscussionPoints,
    forceOpenMdtSetupOnEntry,
    selectedRecordCache,
    authorizedIdentityCache,
    patientDocuments,
    docsLoading,
    docsError,
    docDrawerOpen,
    drawerOverrideIdentity,
    drawerOverrideName,
    docWorkbenchRef,
    drawerTargetIdentity,
    drawerTargetCaseKey,
    mdtSetupOpen,
    mdtModalInstance,
    mdtRegeneration,
    activeMdtMaterialId,
    mdtVersions,
    mdtVersionsLoading,
    mdtVersionsError,
    mdtAutoOpenedForCase,
    ensureRailRecordsLoaded,
    hydratePatientHeaderIfNeeded,
    loadDocumentsForCase,
    openDocumentDrawer,
    clearDocumentsCache,
    loadMdtVersions,
    openMdtSetup,
    handleMdtSetupOpenChange,
    handleOpenMdtReview,
    resetPatientScopedState,
    dispose,
  }
}
