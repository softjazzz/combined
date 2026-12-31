import axios, { type AxiosInstance } from 'axios'
import {
  SICHUAN_WORKSPACE_QUERY_TIMEOUT_MS,
  STANDARD_REQUEST_TIMEOUT_MS,
} from '@/config/requestTimeouts'
import * as apiServiceModule from '@/services/apiService'
import type { ApiRequestConfig } from '@/services/apiService'
import { extractApiErrorMessageFromError, normalizeApiSuccess } from '@/utils/api-envelope'
import type { RunningQcScheduleConfig } from '@/services/running-qc-service'

export type RunningAnalyticsPreset =
  | 'latest'
  | 'date'
  | '7d'
  | '30d'
  | 'this_month'
  | 'last_month'
  | 'custom'

export type RunningCohortMode = 'formal' | 'trial'

export type RunningAgingBucketKey = 'within_1d' | 'days_2_3' | 'days_4_7' | 'over_7d'

export interface RunningAnalyticsMetricDefinition {
  label: string
  numerator: string
  denominator: string
  formula: string
  note: string
}

export interface RunningAnalyticsRangeSummary {
  daily_stock_open_issues: number
  avg_daily_open_issues: number
  range_new_issues: number
  range_dedup_issues: number
  range_rectified_issues: number
  range_reviewable_issues: number
  range_unverifiable_issues: number
  range_rectification_rate: number | null
}

export interface RunningAnalyticsYesterdayComparison {
  has_baseline: boolean
  baseline_date: string
  inpatient_cases_delta: number | null
  should_qc_cases_delta: number | null
  qc_coverage_rate_delta: number | null
  confirmed_issue_cases_delta: number | null
  confirmed_issue_case_rate_delta: number | null
  confirmed_issue_total_delta: number | null
  today_new_issues_delta: number | null
  persisting_issues_delta: number | null
  today_rectified_issues_delta: number | null
  unverifiable_issues_delta: number | null
  rectification_rate_delta: number | null
}

export interface RunningAnalyticsOverview {
  qc_date: string
  is_multi_day: boolean
  start_date: string
  end_date: string
  days_with_data: number
  inpatient_cases: number
  should_qc_cases: number
  completed_cases: number
  partial_completed_cases: number
  failed_cases: number
  not_run_cases: number
  effective_evaluated_cases: number
  qc_coverage_rate: number | null
  rule_decided_count?: number | null
  rule_returned_count?: number | null
  rule_decided_rate?: number | null
  confirmed_issue_cases: number
  confirmed_issue_case_rate: number | null
  confirmed_issue_total: number
  today_new_issues: number
  persisting_issues: number
  today_rectified_issues: number
  unverifiable_issues: number
  reviewable_issues: number
  rectification_rate: number | null
  unverifiable_by_cause: Record<string, number>
  seven_state_totals: Record<string, number>
  range_summary: RunningAnalyticsRangeSummary
  yesterday_comparison: RunningAnalyticsYesterdayComparison
}

export interface RunningAnalyticsTopDefect {
  rule_id: string
  rule_name: string
  count: number
}

export interface RunningAnalyticsEntityRow {
  entity_key: string
  verified: boolean
  rank: number | null
  department?: string
  doctor?: string
  departments?: string[]
  inpatient_cases: number
  should_qc_cases: number
  qc_cases: number
  issue_cases: number
  issue_rate: number | null
  confirmed_issue_total: number
  range_dedup_issues: number
  new_issues: number
  persisting_issues: number
  rectified_issues: number
  reviewable_issues: number
  unverifiable_issues: number
  rectification_rate: number | null
  top_defects: RunningAnalyticsTopDefect[]
}

export interface RunningAnalyticsRuleDeptDist {
  department: string
  department_key?: string
  confirmed_defect_count: number
  affected_patient_count: number
  department_verified: boolean
}

export interface RunningAnalyticsRuleRow {
  rank: number
  is_top10: boolean
  rule_id: string
  rule_name: string
  qc_point: string
  source_document: string
  applicable_evaluated_count: number
  compliant_count: number
  confirmed_defect_count: number
  affected_patient_count: number
  defect_rate: number | null
  not_applicable_count: number
  data_gap_count: number
  manual_review_count: number
  not_due_count: number
  technical_error_count: number
  not_executed_count: number
  department_distribution: RunningAnalyticsRuleDeptDist[]
  prev_confirmed_defect_count: number | null
  delta_confirmed_defect_count: number | null
  prev_defect_rate: number | null
  delta_defect_rate: number | null
}

export interface RunningAnalyticsTrendPoint {
  qc_date: string
  inpatient_cases: number
  effective_evaluated_cases: number
  confirmed_issue_cases: number
  confirmed_issue_case_rate: number | null
  confirmed_issue_total: number
  new_issues: number
  persisting_issues: number
  rectified_issues: number
  reviewable_issues: number
  unverifiable_issues: number
  rectification_rate: number | null
}

export interface RunningAnalyticsRuleTrend {
  rule_id: string
  points: Array<{ qc_date: string; confirmed_defect_count: number }>
}

export interface RunningAnalyticsAgingBucket {
  bucket: RunningAgingBucketKey
  label: string
  issue_count: number
  patient_count: number
  ratio: number | null
}

export interface RunningAnalyticsDashboard {
  scope: {
    scene: string
    source_id: string
    preset: RunningAnalyticsPreset
    start_date: string
    end_date: string
    anchor_date: string
    comparison_period: {
      start_date: string
      end_date: string
      days_with_data: number
    }
    cohort_mode: RunningCohortMode
    department: string | null
    doctor: string | null
    rule_id: string | null
    evaluation_cutoff: string | null
    data_cutoff_time: string | null
    official_run_id: string | null
    official_trigger_mode: string | null
    official_task_status: string | null
  }
  trial_isolation: {
    cohort_mode: RunningCohortMode
    formal_case_count: number
    trial_case_count: number
    excluded_from_formal_ranking: boolean
    notice: string
  }
  available_dates: string[]
  available_departments: string[]
  available_doctors: string[]
  overview: RunningAnalyticsOverview
  departments: RunningAnalyticsEntityRow[]
  unverified_department: RunningAnalyticsEntityRow | null
  doctors: RunningAnalyticsEntityRow[]
  unverified_doctor: RunningAnalyticsEntityRow | null
  rules: RunningAnalyticsRuleRow[]
  top10_rules: RunningAnalyticsRuleRow[]
  trends: {
    daily_series: RunningAnalyticsTrendPoint[]
    top_defect_trends: RunningAnalyticsRuleTrend[]
  }
  aging: {
    anchor_date: string
    total_open_issues: number
    buckets: RunningAnalyticsAgingBucket[]
  }
  metric_definitions: Record<string, RunningAnalyticsMetricDefinition>
}

export interface RunningAnalyticsDrilldownPatient {
  institute_id: string
  patient_id: string
  visit_id: string
  patient_name: string
  inpat_no: string
  bed_no: string | null
  department: string
  department_verified: boolean
  attending_doctor: string
  doctor_verified: boolean
  roster_status: string
  is_trial: boolean
  issue_count: number
  max_age_days: number
  rule_ids: string[]
}

export interface RunningAnalyticsDrilldownIssue {
  id: string
  track_id: string
  qc_date: string
  institute_id: string
  patient_id: string
  visit_id: string
  patient_name: string
  inpat_no: string
  bed_no: string | null
  department: string
  department_display: string
  department_verified: boolean
  attending_doctor: string
  doctor_display: string
  doctor_verified: boolean
  roster_status: string
  is_trial: boolean
  rule_id: string
  rule_name: string
  source_document: string
  issue_object_key: string
  issue_state: string
  business_status_code: string
  first_seen_date: string
  rectified_at: string | null
  age_days: number
  aging_bucket: RunningAgingBucketKey
  aging_bucket_label: string
  consecutive_days: number
  historical_timeliness_defect: boolean
  missing_doc_resolved: boolean
  unverifiable_cause_label: string
  summary_text: string
  evidence_excerpt: string
  remediation_suggestion: string
}

export interface RunningAnalyticsDrilldownResponse {
  scope: {
    preset: string
    start_date: string
    end_date: string
    anchor_date: string
    cohort_mode: RunningCohortMode
    department: string | null
    doctor: string | null
    rule_id: string | null
    issue_state: string
    aging_bucket: string | null
  }
  total: number
  page: number
  page_size: number
  patient_count: number
  patients: RunningAnalyticsDrilldownPatient[]
  items: RunningAnalyticsDrilldownIssue[]
  abnormal_cases: Array<Record<string, unknown>>
}

export interface RunningQcTaskRecord {
  id: string
  run_key: string
  batch_job_id: string | null
  qc_date: string
  evaluation_cutoff: string | null
  data_cutoff_time: string | null
  trigger_mode: string
  task_status: string
  batch_role: 'official' | 'supplemental' | 'retry' | 'superseded' | string
  batch_role_label: string
  cohort_mode?: RunningCohortMode
  included_in_official_stats: boolean
  included_in_trial_stats?: boolean
  version_relation: string
  official_run_id: string | null
  is_trial: boolean
  scope_unverifiable?: boolean
  scope_visibility_note?: string
  formal_cases: number | null
  trial_cases: number | null
  enrolled_cases: number | null
  completed_cases: number | null
  partial_completed_cases: number | null
  failed_cases: number | null
  confirmed_issue_cases: number | null
  new_issues: number | null
  persisting_issues: number | null
  rectified_issues: number | null
  unverifiable_issues: number | null
  data_warnings: string[]
  started_at: string | null
  finished_at: string | null
  created_by: string | null
}

export interface RunningQcTasksResponse {
  total: number
  official_date_count: number
  trial_date_count?: number
  items: RunningQcTaskRecord[]
  schedule: RunningQcScheduleConfig
}

export interface RunningAnalyticsQuery {
  source_id?: string
  preset?: RunningAnalyticsPreset
  qc_date?: string
  start_date?: string
  end_date?: string
  cohort_mode?: RunningCohortMode
  department?: string
  doctor?: string
  rule_id?: string
}

export interface RunningDrilldownQuery extends RunningAnalyticsQuery {
  patient_id?: string
  visit_id?: string
  issue_state?: 'all' | 'open' | 'new' | 'persisting' | 'rectified' | 'unverifiable'
  aging_bucket?: RunningAgingBucketKey | ''
  page?: number
  page_size?: number
}

export interface RunningTasksQuery {
  source_id?: string
  start_date?: string
  end_date?: string
  trigger_mode?: string
  task_status?: string
  limit?: number
}

export interface RunningAnalyticsServiceResult<T> {
  success: boolean
  data?: T
  message?: string
  status?: number
  aborted?: boolean
  filename?: string
}

function resolveApiClient(): AxiosInstance | null {
  try {
    const candidate = (apiServiceModule as { apiClient?: AxiosInstance }).apiClient
    return candidate && typeof candidate.request === 'function' ? candidate : null
  } catch {
    return null
  }
}

function cleanParams(
  params?: Record<string, string | number | boolean | null | undefined>,
): Record<string, string | number | boolean> | undefined {
  if (!params) return undefined
  const out: Record<string, string | number | boolean> = {}
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null) continue
    if (typeof v === 'string' && v.trim() === '') continue
    out[k] = typeof v === 'string' ? v.trim() : v
  }
  return Object.keys(out).length > 0 ? out : undefined
}

function isAbortError(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false
  const rec = error as { name?: unknown; code?: unknown }
  return (
    axios.isCancel(error) ||
    rec.name === 'CanceledError' ||
    rec.name === 'AbortError' ||
    rec.code === 'ERR_CANCELED'
  )
}

function extractHttpStatus(error: unknown): number | undefined {
  if (!error || typeof error !== 'object') return undefined
  const response = (error as { response?: { status?: unknown } }).response
  return typeof response?.status === 'number' ? response.status : undefined
}

async function requestJson<T>(
  config: ApiRequestConfig,
  fallbackMessage: string,
): Promise<RunningAnalyticsServiceResult<T>> {
  const client = resolveApiClient()
  if (!client) {
    return { success: false, message: fallbackMessage }
  }
  try {
    const requestConfig: ApiRequestConfig = {
      ...config,
      skipErrorToast: true,
    }
    const res = await client.request<T>(requestConfig)
    const normalized = normalizeApiSuccess<T>(res?.data)
    if (!normalized.success || normalized.data === undefined || normalized.data === null) {
      return {
        success: false,
        message: normalized.message || fallbackMessage,
        status: res?.status,
      }
    }
    return {
      success: true,
      data: normalized.data,
      message: normalized.message,
      status: res?.status,
    }
  } catch (error) {
    if (isAbortError(error)) {
      return { success: false, aborted: true }
    }
    return {
      success: false,
      status: extractHttpStatus(error),
      message: extractApiErrorMessageFromError(error, fallbackMessage),
    }
  }
}

export function fetchRunningQcAnalyticsDashboard(
  query: RunningAnalyticsQuery = {},
  options: { signal?: AbortSignal } = {},
): Promise<RunningAnalyticsServiceResult<RunningAnalyticsDashboard>> {
  return requestJson<RunningAnalyticsDashboard>(
    {
      method: 'GET',
      url: '/api/v1/qc/running/analytics/dashboard',
      params: cleanParams({ ...query }),
      timeout: SICHUAN_WORKSPACE_QUERY_TIMEOUT_MS,
      signal: options.signal,
    },
    '获取运行病历质控统计分析失败',
  )
}

export function fetchRunningQcAnalyticsDrilldown(
  query: RunningDrilldownQuery = {},
  options: { signal?: AbortSignal } = {},
): Promise<RunningAnalyticsServiceResult<RunningAnalyticsDrilldownResponse>> {
  return requestJson<RunningAnalyticsDrilldownResponse>(
    {
      method: 'GET',
      url: '/api/v1/qc/running/analytics/drilldown',
      params: cleanParams({ ...query }),
      timeout: SICHUAN_WORKSPACE_QUERY_TIMEOUT_MS,
      signal: options.signal,
    },
    '获取运行质控下钻明细失败',
  )
}

export function fetchRunningQcTasks(
  query: RunningTasksQuery = {},
  options: { signal?: AbortSignal } = {},
): Promise<RunningAnalyticsServiceResult<RunningQcTasksResponse>> {
  return requestJson<RunningQcTasksResponse>(
    {
      method: 'GET',
      url: '/api/v1/qc/running/tasks',
      params: cleanParams({ ...query }),
      timeout: STANDARD_REQUEST_TIMEOUT_MS,
      signal: options.signal,
    },
    '获取运行病历质控任务记录失败',
  )
}

export async function exportRunningQcAnalyticsExcel(
  query: RunningAnalyticsQuery = {},
): Promise<RunningAnalyticsServiceResult<Blob>> {
  const client = resolveApiClient()
  if (!client) {
    return { success: false, message: '导出服务不可用' }
  }
  try {
    const requestConfig: ApiRequestConfig = {
      method: 'GET',
      url: '/api/v1/qc/running/analytics/export',
      params: cleanParams({ ...query }),
      responseType: 'blob',
      timeout: SICHUAN_WORKSPACE_QUERY_TIMEOUT_MS,
      skipErrorToast: true,
    }
    const res = await client.request<Blob>(requestConfig)
    const disposition = String(res.headers?.['content-disposition'] || '')
    const utf8Match = disposition.match(/filename\*=UTF-8''([^;]+)/i)
    const fallbackName = `运行病历质控每日报表-${query.qc_date || query.end_date || '最新'}.xlsx`
    let filename = fallbackName
    if (utf8Match?.[1]) {
      try {
        filename = decodeURIComponent(utf8Match[1])
      } catch {
        filename = fallbackName
      }
    }
    return {
      success: true,
      data: res.data,
      filename,
      status: res.status,
    }
  } catch (error) {
    return {
      success: false,
      status: extractHttpStatus(error),
      message: extractApiErrorMessageFromError(error, '导出运行病历质控报表失败'),
    }
  }
}

export function formatAnalyticsPercent(value?: number | null): string {
  if (value === null) return '不可计算'
  if (value === undefined || Number.isNaN(value)) return '—'
  return `${(value * 100).toFixed(1)}%`
}

export function formatAnalyticsDelta(value?: number | null, isPercent = false): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—'
  if (isPercent) {
    const pp = value * 100
    if (Math.abs(pp) < 0.05) return '持平'
    return `${pp > 0 ? '+' : ''}${pp.toFixed(1)}pp`
  }
  const rounded = Math.round(value)
  if (rounded === 0) return '持平'
  return `${rounded > 0 ? '+' : ''}${rounded}`
}
