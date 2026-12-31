import axios, { type AxiosInstance } from 'axios'
import {
  RUN_CREATE_TIMEOUT_MS,
  SICHUAN_WORKSPACE_QUERY_TIMEOUT_MS,
  STANDARD_REQUEST_TIMEOUT_MS,
} from '@/config/requestTimeouts'
import * as apiServiceModule from '@/services/apiService'
import type { ApiRequestConfig } from '@/services/apiService'
import { extractApiErrorMessageFromError, normalizeApiSuccess } from '@/utils/api-envelope'
import { buildCaseRecordKey } from '@/views/workstation-v4/utils/caseRecordKey'
import { QC_RESULT_STATUS_LABELS } from '@/views/workstation-v4/utils/qcResultStatusLabels'
import {
  parseQcTaskTime,
  shanghaiQcTaskTimeParts,
} from '@/views/workstation-v4/utils/qcTaskTime'

export type RunningRosterStatus =
  | 'VERIFIED'
  | 'HIGH'
  | 'NEW'
  | 'POSSIBLE'
  | 'LEAVING'
  | 'OUT'
  | 'CONFLICT'
  | 'UNVERIFIED'
  | 'BLOCKED'

export type RunningIssueFilterStatus =
  | ''
  | 'has_issues'
  | 'new'
  | 'persisting'
  | 'rectified'
  | 'unverifiable'
  | 'incomplete'
  | 'material_gap'
  | 'clean'

export type RunningIssueTrackStatus = 'new' | 'persisting' | 'rectified' | 'unverifiable'

export interface RunningQcOverviewCounts {
  enrolled_cases: number
  completed_cases?: number
  partial_completed_cases?: number
  failed_cases?: number
  material_gap_cases?: number
  clean_cases?: number
  confirmed_issue_cases: number
  new_issues: number
  persisting_issues: number
  rectified_issues: number
  cumulative_rectified_issues?: number
  unverifiable_issues: number
  uncompleted_or_abnormal: number
}

export interface RunningQcScheduleConfig {
  enabled: boolean
  timezone: string
  evaluation_cutoff_time: string
  run_time: string
  max_records?: number | null
  next_due?: string | null
  last_run_status?: string | null
  last_run_date?: string | null
  last_run_at?: string | null
  can_edit?: boolean
  readonly_reason?: string | null
}

export interface RunningOfficialBatch {
  run_id?: string | null
  job_id?: string | null
  batch_job_id?: string | null
  qc_date: string
  task_status?: string | null
  trigger_mode?: string | null
  evaluation_cutoff?: string | null
  finished_at?: string | null
  institute_id?: string | null
}

export interface RunningScheduledAttempt {
  run_id?: string | null
  job_id?: string | null
  batch_job_id?: string | null
  qc_date?: string | null
  task_status?: string | null
  attempted_at?: string | null
  is_official_batch?: boolean
  overrode_official_batch?: boolean
  error_summary?: string | null
  institute_id?: string | null
}

export interface RunningLatestRecheckSummary {
  completed_cases?: number
  updated_cases: number
  failed_cases?: number
  rectified_cases: number
  resolved_to_zero_cases: number
  latest_attempt_status?: 'completed' | 'partial_failed' | 'failed' | string | null
  latest_attempt_at?: string | null
  latest_valid_recheck_at?: string | null
  latest_recheck_at?: string | null
}

export interface RunningLatestRecheckAttempt {
  status: 'completed' | 'partial_failed' | 'failed' | string
  attempted_at?: string | null
  job_id?: string | null
  run_id?: string | null
  completed_count?: number
  error_reason?: string | null
  evaluated_rule_ids?: string[]
  status_label?: string | null
}

// 仅展示服务端逐规则汇总；旧批次或受限视图可缺失字段。
export interface RunningRecheckRuleCounts {
  evaluated_rule_count?: number | null
  technical_error_rule_count?: number | null
  data_gap_rule_count?: number | null
  uncovered_rule_count?: number | null
}

export interface RunningRecheckCaseScope extends RunningRecheckRuleCounts {
  technical_error_labels?: string[] | null
  rule_scope_source?: 'scheduled' | 'explicit' | 'default'
  original_rule_count?: number | null
}

export interface RunningLatestValidRecheck extends RunningRecheckCaseScope {
  has_update: boolean
  status?: string | null
  qc_date?: string | null
  rechecked_at?: string | null
  job_id?: string | null
  run_id?: string | null
  current_issue_count: number
  new_issue_count: number
  persisting_issue_count: number
  rectified_issue_count: number
  unverifiable_issue_count: number
  status_label: string
}

export interface RunningLatestRecheckStatus extends RunningRecheckCaseScope {
  has_update: boolean
  status?: string | null
  qc_date?: string | null
  attempted_at?: string | null
  rechecked_at?: string | null
  job_id?: string | null
  completed_count?: number
  error_reason?: string | null
  latest_attempt_status?: string | null
  current_issue_count?: number
  new_issue_count?: number
  persisting_issue_count?: number
  rectified_issue_count?: number
  unverifiable_issue_count?: number
  status_label: string
}

export interface RunningQcOverview {
  qc_date: string | null
  source_id?: string | null
  source_unavailable?: boolean
  inpatient_source_status?: string | null
  source_error_code?: string | null
  source_error_message?: string | null
  inpatient_batch_id?: string | null
  inpatient_observed_at?: string | null
  latest_qc_time: string | null
  evaluation_cutoff: string | null
  task_status: string
  trigger_mode: string | null
  data_cutoff_time: string | null
  data_warnings: string[]
  trial_only_notice: string
  counts: RunningQcOverviewCounts
  has_official_daily_batch?: boolean
  official_batch?: RunningOfficialBatch | null
  official_batches?: RunningOfficialBatch[]
  latest_scheduled_attempt?: RunningScheduledAttempt | null
  has_failed_scheduled_retry?: boolean
  latest_recheck_summary?: RunningLatestRecheckSummary | null
  schedule: RunningQcScheduleConfig
}

export interface RunningRecordItem {
  record_key: string
  institute_id: string
  patient_id: string
  visit_id: string
  source_id: string
  qc_date?: string | null
  run_id?: string | null
  bed_no: string | null
  bed_reliable: boolean
  patient_name: string
  sex?: string | null
  age?: number | string | null
  inpat_no?: string | null
  department: string
  department_confidence?: string | null
  attending_doctor?: string | null
  admission_date?: string | null
  admission_datetime?: string | null
  los_days?: number | null
  roster_status: RunningRosterStatus | string
  verified_inpatient: boolean
  is_trial: boolean
  latest_qc_time?: string | null
  evaluation_cutoff?: string | null
  qc_status: string
  current_issue_count: number
  new_issue_count: number
  persisting_issue_count: number
  rectified_issue_count: number
  cumulative_rectified_issue_count?: number
  unverifiable_issue_count: number
  abnormal_count: number
  data_gap_count?: number
  manual_review_count?: number
  technical_error_count?: number
  abnormal_reason?: string | null
  has_material_gap?: boolean
  is_clean_pass?: boolean
  latest_job_id?: string | null
  latest_envelope_id?: string | null
  rule_ids_with_issues: string[]
  latest_recheck_attempt?: RunningLatestRecheckAttempt | null
  latest_valid_recheck?: RunningLatestValidRecheck | null
  latest_recheck_status?: RunningLatestRecheckStatus | null
}

export interface RunningRecordActionContext {
  qcDate?: string | null
  latestQcDate?: string | null
  isHistoricalView: boolean
  jobId?: string | null
}

export interface RunningQcRecordsPage {
  items: RunningRecordItem[]
  total: number
  page: number
  page_size: number
  qc_date: string | null
  latest_qc_date?: string | null
  is_historical_view?: boolean
  has_official_daily_batch?: boolean
  has_failed_scheduled_retry?: boolean
  latest_scheduled_attempt?: RunningScheduledAttempt | null
  evaluation_cutoff: string | null
  data_cutoff_time: string | null
  available_dates: string[]
  departments: string[]
  doctors: string[]
}

export interface RunningRecordSnapshotRuleItem {
  rule_id: string
  rule_name?: string
  source_document?: string
  status?: string
  business_status_code?: string
  issue_state?: string | null
  summary_text?: string
  evidence_excerpt?: string
  remediation_suggestion?: string
  first_seen_date?: string | null
  rectified_at?: string | null
}

export interface RunningRecordSnapshotResultResponse {
  case_ref: {
    institute_id: string
    patient_id: string
    visit_id: string
  }
  qc_date: string
  latest_qc_date?: string | null
  is_historical_view: boolean
  snapshot_available: boolean
  snapshot_mode: 'batch_job_saved' | 'frozen_daily_snapshot' | 'unavailable' | 'read_error' | string
  snapshot_notice?: string | null
  result_degraded?: boolean
  degraded_reason?: string | null
  visibility_notice?: string | null
  has_document_snapshot: boolean
  document_snapshot_notice?: string | null
  document_snapshot_captured_at?: string | null
  job_id?: string | null
  root_job_id?: string | null
  material_job_id?: string | null
  record_ref?: string | null
  evaluation_cutoff?: string | null
  completed_at?: string | null
  qc_execution_status?: string
  read_only: boolean
  summary: {
    current_issue_count: number
    new_issue_count: number
    persisting_issue_count: number
    rectified_issue_count: number
    unverifiable_issue_count: number
  }
  items: RunningRecordSnapshotRuleItem[]
  result_payload?: Record<string, unknown> | null
}

export interface RunningRecordSnapshotDocumentItem {
  document_id?: string | null
  title?: string | null
  document_type?: string | null
  source_table?: string | null
  record_time?: string | null
  content?: string | null
}

export interface RunningRecordSnapshotDocumentsResponse {
  case_ref: {
    institute_id: string
    patient_id: string
    visit_id: string
  }
  qc_date: string
  latest_qc_date?: string | null
  is_historical_view: boolean
  job_id?: string | null
  root_job_id?: string | null
  material_job_id?: string | null
  evaluation_cutoff?: string | null
  captured_at?: string | null
  fingerprint?: string | null
  snapshot_available: boolean
  source_view?: 'historical_snapshot' | string
  read_only: boolean
  document_snapshot_notice?: string | null
  documents: RunningRecordSnapshotDocumentItem[]
}

export interface RunningQcOverviewQuery {
  source_id?: string
  qc_date?: string
  department?: string
  doctor?: string
}

export interface RunningQcRecordsQuery {
  source_id?: string
  qc_date?: string
  department?: string
  doctor?: string
  keyword?: string
  issue_status?: RunningIssueFilterStatus | string
  rule_id?: string
  roster_status?: string
  admission_start?: string
  admission_end?: string
  min_los_days?: number
  max_los_days?: number
  page?: number
  page_size?: number
}

export interface RunningIssueTrackItem {
  track_id?: string
  rule_id: string
  rule_name?: string | null
  issue_object_key?: string | null
  issue_summary?: string | null
  status: RunningIssueTrackStatus | string
  latest_result_status?: string | null
  first_seen_at?: string | null
  first_seen_date?: string | null
  last_checked_at?: string | null
  last_checked_date?: string | null
  rectified_at?: string | null
  consecutive_days: number
  deduction_counted_once?: boolean
  historical_timeliness_defect?: boolean
  missing_doc_resolved?: boolean
  unverifiable_reason?: string | null
  source_document?: string | null
  change_type?: 'newly_discovered_after' | 'rectified_after' | 'updated_after' | string
  change_label?: string | null
}

export interface RunningHistoryRunItem {
  run_id?: string
  qc_date: string
  evaluation_cutoff?: string | null
  completed_at?: string | null
  trigger_mode?: string | null
  is_trial?: boolean
  roster_status?: string | null
  current_issue_count?: number
  new_issue_count?: number
  persisting_issue_count?: number
  rectified_issue_count?: number
  unverifiable_issue_count?: number
  status?: string | null
  is_selected_date?: boolean
  period_relation?: 'selected' | 'before' | 'after' | string
}

export interface RunningRecordTrackingSummary {
  current_open: number
  new_count: number
  persisting_count: number
  rectified_count: number
  unverifiable_count: number
}

export interface RunningRecordTrackingResponse {
  case_ref: {
    institute_id: string
    patient_id: string
    visit_id: string
    source_id?: string
  }
  roster_status: RunningRosterStatus | string
  is_trial: boolean
  selected_qc_date?: string | null
  latest_qc_date?: string | null
  is_historical_view?: boolean
  snapshot_available?: boolean
  snapshot_notice?: string | null
  summary: RunningRecordTrackingSummary
  tracks: RunningIssueTrackItem[]
  subsequent_tracks?: RunningIssueTrackItem[]
  history_runs: RunningHistoryRunItem[]
}

export interface RunningManualJobCaseRef {
  institute_id: string
  patient_id: string
  visit_id: string
}

export interface RunningManualJobRequest {
  source_id?: string
  record_refs: RunningManualJobCaseRef[]
  rule_ids?: string[]
  evaluation_cutoff?: string
  request_id?: string
}

export interface RunningManualJobRejectedItem {
  institute_id?: string
  patient_id?: string
  visit_id?: string
  roster_status?: string
  reason: string
}

export interface RunningManualJobResult extends RunningRecheckRuleCounts {
  job_id?: string
  root_job_id?: string
  request_id?: string
  run_key?: string
  idempotent_replay?: boolean
  status?: string
  trigger_mode?: string
  is_trial?: boolean
  evaluation_cutoff?: string | null
  accepted_count?: number
  completed_count?: number
  rejected_count?: number
  rejected?: RunningManualJobRejectedItem[]
  results?: Array<RunningRecheckCaseScope & Record<string, unknown>>
  message?: string
}

export interface RunningScheduleUpdatePayload {
  enabled: boolean
  timezone: string
  evaluation_cutoff_time: string
  run_time: string
  max_records?: number
}

export interface RunningRuleMatrixItem {
  rule_id: string
  rule_name?: string
  qc_point?: string
  group: 'A' | 'B' | 'C' | 'D' | 'E' | string
  running_status: 'adapted' | 'adapted_with_contract' | 'blocked' | 'terminal_only' | string
  is_timeliness?: boolean
  executable_in_running?: boolean
  source_keys?: string[]
  required_fields?: string[]
  contract_requirements?: string[]
  block_reason?: string | null
  note?: string | null
}

export interface RunningRulesMatrixSummary {
  total_active_rules?: number
  total_paused_rules?: number
  total_master_rules?: number
  group_counts?: Record<string, number>
  status_counts?: Record<string, number>
  executable_count?: number
  terminal_only_count?: number
  blocked_count?: number
}

export interface RunningRulesMatrixResponse {
  rule_set_key?: string
  summary?: RunningRulesMatrixSummary
  items: RunningRuleMatrixItem[]
}

export interface RunningQcServiceResult<T> {
  success: boolean
  data?: T
  message?: string
  status?: number
  aborted?: boolean
  unavailable?: boolean
}

export interface RosterStatusPresentation {
  label: string
  shortLabel: string
  tone: 'success' | 'info' | 'warning' | 'danger' | 'neutral'
  blockedForManualRecheck: boolean
  blockReason: string
}

export const ROSTER_STATUS_PRESENTATION: Record<string, RosterStatusPresentation> = {
  VERIFIED: {
    label: '权威在院',
    shortLabel: '权威在院',
    tone: 'success',
    blockedForManualRecheck: false,
    blockReason: '',
  },
  HIGH: {
    label: '推定试评',
    shortLabel: '推定试评',
    tone: 'info',
    blockedForManualRecheck: false,
    blockReason: '',
  },
  NEW: {
    label: '新入院',
    shortLabel: '新入院',
    tone: 'info',
    blockedForManualRecheck: false,
    blockReason: '',
  },
  POSSIBLE: {
    label: '疑似在院',
    shortLabel: '疑似在院',
    tone: 'warning',
    blockedForManualRecheck: false,
    blockReason: '',
  },
  LEAVING: {
    label: '疑似离院',
    shortLabel: '疑似离院',
    tone: 'warning',
    blockedForManualRecheck: true,
    blockReason: '疑似离院，已暂停运行质控，请先核实在院状态',
  },
  OUT: {
    label: '已出院',
    shortLabel: '已出院',
    tone: 'neutral',
    blockedForManualRecheck: true,
    blockReason: '已出院，不再发起运行质控，请前往终末病历质控查看',
  },
  CONFLICT: {
    label: '状态冲突',
    shortLabel: '冲突',
    tone: 'danger',
    blockedForManualRecheck: true,
    blockReason: '在院身份或状态存在冲突，已暂停运行质控，请先核实主索引与入出院记录',
  },
  UNVERIFIED: {
    label: '待核实',
    shortLabel: '待核实',
    tone: 'warning',
    blockedForManualRecheck: false,
    blockReason: '',
  },
  BLOCKED: {
    label: '已拦截',
    shortLabel: '已拦截',
    tone: 'danger',
    blockedForManualRecheck: true,
    blockReason: '当前在院状态异常或存在出院线索，暂不支持发起运行质控',
  },
}

export const BLOCKED_MANUAL_RECHECK_STATUSES = new Set(['OUT', 'CONFLICT', 'LEAVING', 'BLOCKED'])

export function getRosterStatusPresentation(status?: string | null): RosterStatusPresentation {
  const normalized = String(status || '').trim().toUpperCase()
  return (
    ROSTER_STATUS_PRESENTATION[normalized] ?? {
      label: normalized || '状态待核实',
      shortLabel: normalized || '待核实',
      tone: 'neutral',
      blockedForManualRecheck: false,
      blockReason: '',
    }
  )
}

export function formatRunningQcTimestamp(value?: string | null): string {
  const date = parseQcTaskTime(value)
  if (!date) return '—'
  const { year, month, day, hour, minute } = shanghaiQcTaskTimeParts(date)
  return `${year}-${month}-${day} ${hour}:${minute}`
}

export function formatRunningQcResultStatus(status?: string | null): string {
  const key = String(status || '').trim().toLowerCase()
  if (key in QC_RESULT_STATUS_LABELS) {
    return QC_RESULT_STATUS_LABELS[key as keyof typeof QC_RESULT_STATUS_LABELS]
  }
  return key || '未知状态'
}

export function isRunningRecordMaterialIncomplete(row: RunningRecordItem): boolean {
  if (row.has_material_gap === true) return true
  const status = String(row.qc_status || '').trim().toLowerCase()
  return (
    Number(row.data_gap_count || 0) > 0 ||
    Number(row.unverifiable_issue_count || 0) > 0 ||
    (status === 'completed' && Number(row.abnormal_count || 0) > 0)
  )
}

export function isRunningRecordCleanPass(row: RunningRecordItem): boolean {
  if (typeof row.is_clean_pass === 'boolean') return row.is_clean_pass
  const status = String(row.qc_status || '').trim().toLowerCase()
  return (
    status === 'completed' &&
    Number(row.current_issue_count || 0) === 0 &&
    !isRunningRecordMaterialIncomplete(row) &&
    Number(row.abnormal_count || 0) === 0 &&
    Number(row.unverifiable_issue_count || 0) === 0
  )
}

export function getRunningExecutionStatusPresentation(
  row: Pick<RunningRecordItem, 'qc_status'>,
): { label: string; pillClass: string } | null {
  const status = String(row.qc_status || '').trim().toLowerCase()
  if (status === 'failed') {
    return { label: '未完成，待重试', pillClass: 'running-qc-pill--danger' }
  }
  if (status === 'partial_failed') {
    return { label: '部分完成', pillClass: 'running-qc-pill--warning' }
  }
  if (status === 'not_run' || status === 'blocked') {
    return { label: '暂未执行', pillClass: '' }
  }
  return null
}

export function resolveRunningRecordKey(
  item: Pick<RunningRecordItem, 'record_key' | 'institute_id' | 'patient_id' | 'visit_id'>,
): string {
  const explicit = String(item.record_key || '').trim()
  if (explicit) return explicit
  return buildCaseRecordKey(item.institute_id, item.patient_id, item.visit_id) ?? ''
}

export interface ManualRecheckEligibility {
  eligible: RunningRecordItem[]
  blocked: Array<{ item: RunningRecordItem; reason: string }>
  hasTrialCases: boolean
}

export function evaluateManualRecheckEligibility(
  items: readonly RunningRecordItem[],
): ManualRecheckEligibility {
  const eligible: RunningRecordItem[] = []
  const blocked: Array<{ item: RunningRecordItem; reason: string }> = []
  let hasTrialCases = false

  for (const item of items) {
    const status = String(item.roster_status || '').trim().toUpperCase()
    const presentation = getRosterStatusPresentation(status)
    if (BLOCKED_MANUAL_RECHECK_STATUSES.has(status) || presentation.blockedForManualRecheck) {
      blocked.push({
        item,
        reason: presentation.blockReason || '当前在院状态不支持发起运行质控',
      })
      continue
    }
    if (item.is_trial || status === 'HIGH' || !item.verified_inpatient) {
      hasTrialCases = true
    }
    eligible.push(item)
  }

  return { eligible, blocked, hasTrialCases }
}

function isAbortError(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false
  const record = error as { name?: unknown; code?: unknown }
  return (
    axios.isCancel(error) ||
    record.name === 'CanceledError' ||
    record.name === 'AbortError' ||
    record.code === 'ERR_CANCELED'
  )
}

function extractHttpStatus(error: unknown): number | undefined {
  if (!error || typeof error !== 'object') return undefined
  const response = (error as { response?: { status?: unknown } }).response
  return typeof response?.status === 'number' ? response.status : undefined
}

function cleanParams(
  params?: Record<string, string | number | boolean | null | undefined>,
): Record<string, string | number | boolean> | undefined {
  if (!params) return undefined
  const result: Record<string, string | number | boolean> = {}
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null) continue
    if (typeof value === 'string' && value.trim() === '') continue
    result[key] = typeof value === 'string' ? value.trim() : value
  }
  return Object.keys(result).length > 0 ? result : undefined
}

function resolveApiClient(): AxiosInstance | null {
  try {
    const candidate = (apiServiceModule as { apiClient?: AxiosInstance }).apiClient
    return candidate && typeof candidate.request === 'function' ? candidate : null
  } catch {
    return null
  }
}

async function requestRunningApi<T>(
  config: ApiRequestConfig,
  fallbackMessage: string,
): Promise<RunningQcServiceResult<T>> {
  const client = resolveApiClient()
  if (!client) {
    return {
      success: false,
      unavailable: true,
      message: fallbackMessage,
    }
  }
  try {
    const requestConfig: ApiRequestConfig = {
      ...config,
      skipErrorToast: true,
    }
    const response = await client.request<T>(requestConfig)
    if (!response || response.data === undefined || response.data === null) {
      return {
        success: false,
        unavailable: true,
        message: fallbackMessage,
      }
    }
    const normalized = normalizeApiSuccess<T>(response.data)
    if (!normalized.success || normalized.data === undefined || normalized.data === null) {
      return {
        success: false,
        message: normalized.message || fallbackMessage,
        status: response.status,
      }
    }
    return {
      success: true,
      data: normalized.data,
      message: normalized.message,
      status: response.status,
    }
  } catch (error) {
    if (isAbortError(error)) {
      return { success: false, aborted: true }
    }
    const status = extractHttpStatus(error)
    return {
      success: false,
      status,
      unavailable: status === 404 || status === undefined,
      message: extractApiErrorMessageFromError(error, fallbackMessage),
    }
  }
}

export function fetchRunningQcOverview(
  query: RunningQcOverviewQuery = {},
  options: { signal?: AbortSignal } = {},
): Promise<RunningQcServiceResult<RunningQcOverview>> {
  return requestRunningApi<RunningQcOverview>(
    {
      method: 'GET',
      url: '/api/v1/qc/running/overview',
      params: cleanParams({ ...query }),
      timeout: STANDARD_REQUEST_TIMEOUT_MS,
      signal: options.signal,
    },
    '获取运行病历质控概览失败',
  )
}

export function fetchRunningQcRecords(
  query: RunningQcRecordsQuery = {},
  options: { signal?: AbortSignal } = {},
): Promise<RunningQcServiceResult<RunningQcRecordsPage>> {
  return requestRunningApi<RunningQcRecordsPage>(
    {
      method: 'GET',
      url: '/api/v1/qc/running/records',
      params: cleanParams({ ...query }),
      timeout: SICHUAN_WORKSPACE_QUERY_TIMEOUT_MS,
      signal: options.signal,
    },
    '获取运行病历质控列表失败',
  )
}

export function fetchRunningRecordTracking(
  params: {
    visit_id: string
    institute_id: string
    patient_id: string
    source_id?: string
    qc_date?: string
  },
  options: { signal?: AbortSignal } = {},
): Promise<RunningQcServiceResult<RunningRecordTrackingResponse>> {
  const visitId = String(params.visit_id || '').trim()
  if (!visitId) {
    return Promise.resolve({ success: false, message: '缺少住院号，无法读取跨日整改追踪' })
  }
  return requestRunningApi<RunningRecordTrackingResponse>(
    {
      method: 'GET',
      url: `/api/v1/qc/running/records/${encodeURIComponent(visitId)}/tracking`,
      params: cleanParams({
        institute_id: params.institute_id,
        patient_id: params.patient_id,
        source_id: params.source_id,
        qc_date: params.qc_date,
      }),
      timeout: STANDARD_REQUEST_TIMEOUT_MS,
      signal: options.signal,
    },
    '获取跨日整改追踪失败',
  )
}

export function fetchRunningRecordSnapshotResult(
  params: {
    visit_id: string
    institute_id: string
    patient_id: string
    qc_date: string
    source_id?: string
    job_id?: string
  },
  options: { signal?: AbortSignal } = {},
): Promise<RunningQcServiceResult<RunningRecordSnapshotResultResponse>> {
  const visitId = String(params.visit_id || '').trim()
  const qcDate = String(params.qc_date || '').trim()
  if (!visitId || !qcDate) {
    return Promise.resolve({ success: false, message: '缺少住院号或质控日期，无法读取当日快照' })
  }
  return requestRunningApi<RunningRecordSnapshotResultResponse>(
    {
      method: 'GET',
      url: `/api/v1/qc/running/records/${encodeURIComponent(visitId)}/snapshot-result`,
      params: cleanParams({
        institute_id: params.institute_id,
        patient_id: params.patient_id,
        source_id: params.source_id,
        qc_date: qcDate,
        job_id: params.job_id,
      }),
      timeout: STANDARD_REQUEST_TIMEOUT_MS,
      signal: options.signal,
    },
    '读取当日历史质控快照失败',
  )
}

export function fetchRunningRecordSnapshotDocuments(
  params: {
    visit_id: string
    institute_id: string
    patient_id: string
    qc_date: string
    source_id?: string
    job_id?: string
  },
  options: { signal?: AbortSignal } = {},
): Promise<RunningQcServiceResult<RunningRecordSnapshotDocumentsResponse>> {
  const visitId = String(params.visit_id || '').trim()
  const qcDate = String(params.qc_date || '').trim()
  if (!visitId || !qcDate) {
    return Promise.resolve({ success: false, message: '缺少住院号或质控日期，无法读取当日病历原文快照' })
  }
  return requestRunningApi<RunningRecordSnapshotDocumentsResponse>(
    {
      method: 'GET',
      url: `/api/v1/qc/running/records/${encodeURIComponent(visitId)}/snapshot-documents`,
      params: cleanParams({
        institute_id: params.institute_id,
        patient_id: params.patient_id,
        source_id: params.source_id,
        qc_date: qcDate,
        job_id: params.job_id,
      }),
      timeout: STANDARD_REQUEST_TIMEOUT_MS,
      signal: options.signal,
    },
    '读取当日历史病历原文快照失败',
  )
}

export function submitRunningManualJob(
  payload: RunningManualJobRequest,
): Promise<RunningQcServiceResult<RunningManualJobResult>> {
  return requestRunningApi<RunningManualJobResult>(
    {
      method: 'POST',
      url: '/api/v1/qc/running/jobs/manual',
      data: payload,
      timeout: RUN_CREATE_TIMEOUT_MS,
    },
    '发起手动运行质控复查失败',
  )
}

export function fetchRunningQcSchedule(
  options: { signal?: AbortSignal } = {},
): Promise<RunningQcServiceResult<RunningQcScheduleConfig>> {
  return requestRunningApi<RunningQcScheduleConfig>(
    {
      method: 'GET',
      url: '/api/v1/qc/running/schedule',
      timeout: STANDARD_REQUEST_TIMEOUT_MS,
      signal: options.signal,
    },
    '获取凌晨运行质控定时配置失败',
  )
}

export function updateRunningQcSchedule(
  payload: RunningScheduleUpdatePayload,
): Promise<RunningQcServiceResult<RunningQcScheduleConfig>> {
  return requestRunningApi<RunningQcScheduleConfig>(
    {
      method: 'PUT',
      url: '/api/v1/qc/running/schedule',
      data: payload,
      timeout: STANDARD_REQUEST_TIMEOUT_MS,
    },
    '更新凌晨运行质控定时配置失败',
  )
}

export function fetchRunningRulesMatrix(
  options: { signal?: AbortSignal } = {},
): Promise<RunningQcServiceResult<RunningRulesMatrixResponse>> {
  return requestRunningApi<RunningRulesMatrixResponse>(
    {
      method: 'GET',
      url: '/api/v1/qc/running/rules-matrix',
      timeout: STANDARD_REQUEST_TIMEOUT_MS,
      signal: options.signal,
    },
    '获取55条规则运行适配说明失败',
  )
}
