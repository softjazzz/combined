import { ApiService } from '@/services/apiService'

export interface JobRuleBreakdownRow {
  rule_id: string
  rule_name: string
  total_count: number
  compliant: number
  non_compliant: number
  not_applicable: number
  data_gap: number
  technical_error: number
  not_executed: number
  tokens_total: number
  defect_rate: number
  seven_state_counts?: Record<string, number>
}

export interface JobRuleBreakdownResponse {
  job_id: string
  source: string
  total_rules: number
  total_items: number
  total_defects: number
  seven_state_counts?: Record<string, number>
  rules: JobRuleBreakdownRow[]
}

export interface EvaluationItemRow {
  id: string
  job_id: string
  record_ref: string
  department: string
  scene: string
  rule_set_key: string
  rule_set_version: string
  rule_id: string
  rule_name: string
  status: string
  reason_code: string
  business_status_code?: string
  business_status?: string
  business_status_label?: string
  business_reason_summary?: string
  business_dimension?: string
  data_gap_subcode?: string | null
  defect_level: string
  score_deduct: number
  executor_type: string
  tokens_total: number
  duration_seconds: number
  evaluated_at: string
}

export interface JobEvaluationItemsPage {
  job_id: string
  total: number
  page: number
  page_size: number
  items: EvaluationItemRow[]
}

export interface DepartmentDefectGroup {
  institute_id: string
  department: string
  total_items: number
  evaluated_items: number
  defect_items: number
  data_gap_items: number
  defect_rate: number
  seven_state_counts?: Record<string, number>
}

export interface DepartmentDefectSummaryResponse {
  source: string
  institute_id: string | null
  department: string | null
  rule_set_key: string | null
  days: number | null
  total_groups: number
  seven_state_counts?: Record<string, number>
  groups: DepartmentDefectGroup[]
}

export interface LlmDailyStatItem {
  stat_date: string
  provider_code: string
  model: string
  business_scene: string
  total_calls: number
  success_calls: number
  error_calls: number
  success_rate: number
  input_tokens: number
  output_tokens: number
  total_tokens: number
  cached_input_tokens: number
  avg_latency_ms: number
}

export interface LlmDailyStatsSummary {
  total_calls: number
  success_calls: number
  error_calls: number
  success_rate: number
  input_tokens: number
  output_tokens: number
  total_tokens: number
  cached_input_tokens: number
  avg_latency_ms: number
}

export interface LlmDailyStatsResponse {
  days: number
  summary: LlmDailyStatsSummary
  items: LlmDailyStatItem[]
}

export interface CanonicalDepartmentItem {
  id: string
  code: string
  name: string
  category: string
  is_active: boolean
  sort_order: number
}

export interface CanonicalDepartmentListResponse {
  total: number
  items: CanonicalDepartmentItem[]
}

const BASE = '/api/v1/qc/analytics'

export async function fetchJobRuleBreakdown(
  jobId: string,
  signal?: AbortSignal,
): Promise<JobRuleBreakdownResponse | null> {
  const res = await ApiService.get<JobRuleBreakdownResponse>(
    `${BASE}/jobs/${encodeURIComponent(jobId)}/rule-breakdown`,
    undefined,
    { signal },
  )
  return res.success && res.data ? res.data : null
}

export async function fetchJobEvaluationItems(
  jobId: string,
  params: {
    department?: string
    rule_id?: string
    status?: string
    reason_code?: string
    page?: number
    page_size?: number
  },
  signal?: AbortSignal,
): Promise<JobEvaluationItemsPage | null> {
  const res = await ApiService.get<JobEvaluationItemsPage>(
    `${BASE}/jobs/${encodeURIComponent(jobId)}/items`,
    params,
    { signal },
  )
  return res.success && res.data ? res.data : null
}

export async function fetchDepartmentDefectSummary(
  params: {
    institute_id?: string
    department?: string
    rule_set_key?: string
    days?: number
  },
  signal?: AbortSignal,
): Promise<DepartmentDefectSummaryResponse | null> {
  const res = await ApiService.get<DepartmentDefectSummaryResponse>(
    `${BASE}/departments/defect-summary`,
    params,
    { signal },
  )
  return res.success && res.data ? res.data : null
}

export async function fetchLlmDailyStats(
  params: {
    days?: number
    provider_code?: string
    model?: string
    business_scene?: string
  },
  signal?: AbortSignal,
): Promise<LlmDailyStatsResponse | null> {
  const res = await ApiService.get<LlmDailyStatsResponse>(
    `${BASE}/llm-daily-stats`,
    params,
    { signal },
  )
  return res.success && res.data ? res.data : null
}

export async function fetchCanonicalDepartments(
  signal?: AbortSignal,
): Promise<CanonicalDepartmentItem[]> {
  const res = await ApiService.get<CanonicalDepartmentListResponse>(
    `${BASE}/dictionaries/departments`,
    { active_only: true },
    { signal },
  )
  return res.success && res.data && Array.isArray(res.data.items) ? res.data.items : []
}
