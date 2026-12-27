import {
  PATIENT_PANORAMA_SKELETON_TIMEOUT_MS,
  WARD_ROUND_FOCUS_TIMEOUT_MS,
} from '@/config/requestTimeouts'
import { apiClient, type ApiRequestConfig } from '@/services/apiService'
import { normalizeApiSuccess } from '@/utils/api-envelope'

export type RoundWindow = 'round' | '24' | '48' | '72'

export interface RoundRequest {
  visitId: string
  patient_id: string
  institute_id: string
  window: RoundWindow
  replay_at: string
}

export interface RoundSource {
  document_id: string
  title: string
  label?: string
  source_id?: string
  snippet?: string
  time: string
  table: string
  role?: 'current' | 'previous' | 'narrative' | 'followup'
}

export interface RoundFact {
  kind: string
  text: string
  sources: RoundSource[]
  context_note?: string
  reference_only?: boolean
  background_only?: boolean
  state?: string
  previous?: string
  delta?: string
  unit?: string
  reference?: string
  flag?: string
}

export interface RoundTopic {
  name: string
  state: 'current' | 'history' | 'pending'
  evidence: RoundFact | null
  history: RoundFact | null
  plan: RoundFact | null
  order: RoundFact | null
}

export interface RoundReview {
  specialty: string
  stage: string
  basis: string
  topics: RoundTopic[]
  checks?: { name: string; question: string; reason: string; reference?: RoundFact }[]
  continuing?: { name: string; origin: RoundFact; progress: RoundFact | null }[]
  availability?: { reports: number; notes: number; orders: number; plans: number; history: number }
}

export interface ClinicalTimerItem {
  key: string
  label: string
  value_text: string
  days: number
  hours: number
  anchor_time: string
  detail: string
  source_table: string
  source_document_id: string
  tone: 'neutral' | 'info'
}

export type PlanTrackingStatus =
  | 'evidence_matched'
  | 'ordered_pending_result'
  | 'unmatched_so_far'

export interface PlanTrackingItem {
  item_id: string
  text: string
  action: string
  target: string
  site: string
  modality: 'definite' | 'conditional' | 'uncertain'
  condition: string
  target_date: string
  time_of_day: string
  status: PlanTrackingStatus
  status_label: string
  status_detail: string
  origin_time: string
  origin_title: string
  elapsed_hours: number
  sources: RoundSource[]
  followup_sources: RoundSource[]
}

export interface PlanTrackingGroup {
  today_followup: PlanTrackingItem[]
  tomorrow_plan: PlanTrackingItem[]
  data_updated_at: string
}

export interface NewAbnormalAlertItem {
  alert_id: string
  category:
    | 'critical_value'
    | 'pathology'
    | 'micro_culture'
    | 'consultation_opinion'
    | 'positive_exam'
    | 'abnormal_lab'
  category_label: string
  title: string
  summary: string
  event_time: string
  elapsed_hours: number
  data_updated_at: string
  sources: RoundSource[]
}

export interface InpatientSignalCase {
  institute_id: string
  patient_id: string
  visit_id: string
}

export interface InpatientCaseSignal {
  admission_days: number | null
  post_op_days: number | null
  new_report_count: number | null
  new_consultation_count: number | null
  new_critical_count: number | null
  latest_data_time: string | null
}

export type InpatientSignalStatus = 'ok' | 'partial' | 'unavailable'

export interface InpatientMetricAvailability {
  admission?: boolean
  post_op?: boolean
  new_report?: boolean
  new_consultation?: boolean
  new_critical?: boolean
}

export interface InpatientSignalsResponse {
  scope_title: string
  data_updated_at: string
  lookback_hours: number
  signal_status?: InpatientSignalStatus
  unavailable_sources?: string[]
  metric_availability?: InpatientMetricAvailability
  signals: Record<string, InpatientCaseSignal>
}

export interface RoundBrief {
  review?: RoundReview
  mode: 'live' | 'discharged' | 'replay'
  version: string
  start: string
  end: string
  day: number | null
  anchor: string
  round_times: string[]
  facts: RoundFact[]
  tasks: RoundFact[]
  bedside?: RoundFact[]
  history?: RoundFact[]
  reminders: string[]
  gaps: string[]
  clinical_timers?: ClinicalTimerItem[]
  plan_tracking?: PlanTrackingGroup
  new_abnormal_alerts?: NewAbnormalAlertItem[]
  data_updated_at?: string
}

export interface RoundFocus {
  status: 'ready' | 'unavailable' | 'failed' | 'empty' | 'stale'
  selection?: 'local' | null
  questions: { question: string; evidence: RoundFact }[]
  total_eligible?: number
  remaining_count?: number
  remaining_critical_count?: number
}

export interface RoundAiCitation {
  index: number
  source_id: string
  document_id: string
  table: string
  title: string
  label: string
  time: string
  role?: string
  snippet: string
}

export interface RoundAiProblem {
  title: string
  status: string
  current_situation: string
  change_summary?: string
  bedside_check?: string
  check_type?: string
  evidence_quote?: string
  source_ids: string[]
  sources: RoundSource[]
  citation_indices?: number[]
  pinned_critical?: boolean
}

export interface RoundAiLabTrend {
  name: string
  specimen?: string
  previous: string
  current: string
  delta: string
  unit: string
  flag?: string
  reference?: string
  time: string
  document_id: string
}

export interface RoundAiChange {
  summary: string
  trend?: string
  source_ids: string[]
  sources: RoundSource[]
  citation_indices?: number[]
}

export interface RoundAiPlanFollowup {
  plan: string
  status: string
  detail: string
  source_ids: string[]
  sources: RoundSource[]
  citation_indices?: number[]
}

export interface RoundAiUnresolved {
  issue: string
  source_ids: string[]
  sources: RoundSource[]
  citation_indices?: number[]
}

export interface RoundAiFocusItem {
  title: string
  reason: string
  source_ids: string[]
  sources: RoundSource[]
  citation_indices?: number[]
  pinned_critical?: boolean
}

export interface RoundAiBedsideQuestion {
  question: string
  target: string
  check_type?: string
  source_ids: string[]
  sources: RoundSource[]
  citation_indices?: number[]
}

export type AiBriefingMode = 'auto' | 'deep' | 'fast'

export interface RoundAiBriefing {
  status: 'ready' | 'empty' | 'unavailable' | 'busy' | 'failed' | 'stale'
  schema_version?: string
  cache_hit?: boolean
  model?: string
  source_count?: number
  requested_mode?: AiBriefingMode
  thinking_mode?: 'deep' | 'fast'
  thinking_reason?: string
  fallback_from_deep?: boolean
  generated_at?: string
  clinical_problems?: RoundAiProblem[]
  citations?: RoundAiCitation[]
  lab_trends?: RoundAiLabTrend[]
  clinical_changes: RoundAiChange[]
  plan_followup: RoundAiPlanFollowup[]
  unresolved_issues: RoundAiUnresolved[]
  round_focus: RoundAiFocusItem[]
  bedside_questions: RoundAiBedsideQuestion[]
}

// 查房后端时间统一为院内本地无时区 ISO 串（Asia/Shanghai），集中格式化避免重复切片与误按 UTC 偏移。
export function formatWardRoundTime(iso?: string): string {
  return iso ? iso.slice(0, 16).replace('T', ' ') : ''
}

// 历史查房回放选项：若同一分钟存在多个不同查房时点，自动补充秒级避免下拉文案重复。
export function formatWardRoundReplayTime(iso: string, allTimes: readonly string[]): string {
  const minute = formatWardRoundTime(iso)
  if (!minute || iso.length < 19) return minute
  const sameMinuteCount = allTimes.reduce(
    (count, item) => (formatWardRoundTime(item) === minute ? count + 1 : count),
    0,
  )
  return sameMinuteCount > 1 ? iso.slice(0, 19).replace('T', ' ') : minute
}

export function formatWardRoundShortTime(iso?: string): string {
  return iso ? iso.slice(5, 16).replace('T', ' ') : ''
}

// 院外复制仅允许固定标签、计数和受限格式的检验数值。文书正文、标题、编号和日期均不进入剪贴板。
export function buildRoundCopy(brief: RoundBrief): string {
  const lines = [
    brief.mode === 'replay' ? '查房准备（历史回放）' : '查房准备',
    '新增记录 ' + brief.facts.length + ' 条，待核实计划 ' + brief.tasks.length + ' 项',
    '危急值记录 ' + brief.facts.filter((item) => item.kind === '危急值').length + ' 条',
  ]
  const numericLab = /^(血红蛋白|白细胞|血小板|血钾|血钠|肌酐|血糖|C反应蛋白) \d{1,5}(?:\.\d{1,4})? (g\/L|mg\/L|mmol\/L|μmol\/L|10\^9\/L|×10⁹\/L)$/
  for (const item of brief.facts) {
    if (item.kind === '检验' && numericLab.test(item.text)) lines.push(item.text)
  }
  if (brief.gaps.length) lines.push('部分资料未取得')
  lines.push('仅摘录部分数值，不含病历原文，请核对原始记录。')
  return lines.join('\n')
}

function unpack<T>(body: unknown): T {
  const result = normalizeApiSuccess<T>(body)
  if (!result.success || !result.data) throw new Error('查房资料不可用')
  return result.data
}

function endpoint(visit: string) {
  return '/api/v1/patient-panorama/' + encodeURIComponent(visit) + '/ward-round'
}

export async function loadRound({ visitId, ...params }: RoundRequest, signal: AbortSignal) {
  const config: ApiRequestConfig = {
    params,
    signal,
    skipErrorToast: true,
    timeout: PATIENT_PANORAMA_SKELETON_TIMEOUT_MS,
  }
  const response = await apiClient.get(endpoint(visitId), config)
  return unpack<RoundBrief>(response.data)
}

export async function loadInpatientSignals(
  cases: readonly InpatientSignalCase[],
  options: { lookbackHours?: number; signal?: AbortSignal } = {},
): Promise<InpatientSignalsResponse> {
  if (!cases.length) {
    return {
      scope_title: '在院患者速览',
      data_updated_at: '',
      lookback_hours: options.lookbackHours ?? 24,
      signals: {},
    }
  }
  const config: ApiRequestConfig = {
    signal: options.signal,
    skipErrorToast: true,
    timeout: PATIENT_PANORAMA_SKELETON_TIMEOUT_MS,
  }
  const response = await apiClient.post(
    '/api/v1/patient-panorama/inpatient-signals',
    {
      cases: cases.slice(0, 25),
      lookback_hours: options.lookbackHours ?? 24,
    },
    config,
  )
  return unpack<InpatientSignalsResponse>(response.data)
}

export async function loadFocus(
  { visitId, ...params }: RoundRequest,
  version: string,
  signal: AbortSignal,
): Promise<RoundFocus> {
  const config: ApiRequestConfig = {
    signal,
    skipErrorToast: true,
    timeout: WARD_ROUND_FOCUS_TIMEOUT_MS,
  }
  const response = await apiClient.post(
    endpoint(visitId) + '/focus',
    { ...params, version },
    config,
  )
  return unpack<RoundFocus>(response.data)
}

export async function loadAiBriefing(
  { visitId, ...params }: RoundRequest,
  version: string,
  signal: AbortSignal,
  forceRefresh = false,
  mode: AiBriefingMode = 'auto',
): Promise<RoundAiBriefing> {
  const config: ApiRequestConfig = {
    signal,
    skipErrorToast: true,
    timeout: Math.max(WARD_ROUND_FOCUS_TIMEOUT_MS, 65_000),
  }
  const response = await apiClient.post(
    endpoint(visitId) + '/ai-briefing',
    { ...params, version, force_refresh: forceRefresh, mode },
    config,
  )
  return unpack<RoundAiBriefing>(response.data)
}
