/** 全病历质控首页的权威聚合范围。三坐标只在下钻时使用，首页不以单一 visit_id 识别病历。 */
export interface ClinicalQcHomeScope {
  hospital_scope: 'all' | 'institute' | 'doctor' | string
  department: string | null
  scene: string
  rule_set_key: string
  rule_set_version: string
  generated_at: string
}

export interface ClinicalQcHomePriorityItem {
  record_key: string
  institute_id: string
  patient_id: string
  visit_id: string
  patient_name?: string
  department: string
  priority_kind: 'non_compliant' | 'data_gap' | 'uncertain' | string
  status_counts: Record<string, number>
  completed_at?: string | null
}

export interface ClinicalQcHomeDepartmentItem {
  department: string
  records_total: number
  completed_record_total: number
  partial_failed_record_total?: number
  high_risk_review_total: number
  data_gap_record_total: number
  uncertain_record_total: number
  defect_total: number
  average_defect_count: number
}

export interface ClinicalQcHomePhysicianItem {
  physician: string
  records_total: number
  completed_record_total: number
  partial_failed_record_total?: number
  high_risk_review_total: number
  data_gap_record_total: number
  uncertain_record_total: number
  defect_total: number
  average_defect_count: number
}

/** 首页“高频问题”：单条规则判出确定问题的病历数（同一病历同一规则只计一次），按病历数降序。 */
export interface ClinicalQcHomeRuleItem {
  rule_id: string
  rule_name: string
  source_document: string
  non_compliant_record_total: number
}

export interface ClinicalQcHomeProjection {
  scope: ClinicalQcHomeScope
  kpis: {
    records_total: number
    qc_pending_total: number
    qc_completed_total: number
    qc_partial_failed_total?: number
    qc_failed_total?: number
    high_risk_review_total: number
  }
  data_health: {
    source_sync_status: 'unknown' | string
    source_error_total: number
    technical_error_total: number
    running_task_total: number | null
    running_task_state: 'unknown' | string
    last_successful_qc_at: string | null
  }
  canonical_status_counts: Record<string, number>
  priority_items: ClinicalQcHomePriorityItem[]
  department_distribution: ClinicalQcHomeDepartmentItem[]
  physician_distribution: ClinicalQcHomePhysicianItem[]
  rule_family_distribution: ClinicalQcHomeRuleItem[]
  trend: unknown | null
  comparison: unknown | null
}

/** GET /api/v1/workstation/qc-home 返回的全病历质控首页数据。 */
export interface ClinicalQcHomePayload {
  department_options: string[]
  scope: ClinicalQcHomeScope
  clinical_qc: ClinicalQcHomeProjection
}

export type QcHomePeriodType = 'today' | 'last_7d'

export interface QcHomePeriodStatsScope {
  period: QcHomePeriodType
  time_basis: 'qc_completed_at' | string
  timezone: string
  date_from: string
  date_to: string
  window_start?: string | null
  window_end?: string | null
  department: string | null
  hospital_scope: 'all' | 'institute' | 'doctor' | string
  rule_set_key: string
  rule_set_version: string
  generated_at: string
}

export interface QcHomePeriodStatsKpis {
  qc_record_total: number
  qc_completed_total: number
  qc_partial_failed_total: number
  completed_event_total: number
  problem_record_total: number
  problem_rate: number
  defect_total: number
  average_defect_count: number
  without_confirmed_problem_total: number
}

export interface QcHomePeriodTrendItem {
  bucket: string
  label: string
  latest_record_total: number
  completed_event_total: number
  problem_record_total: number
  defect_total: number
  is_today: boolean
  is_future: boolean
}

export interface QcHomePeriodDepartmentItem {
  department: string
  record_total: number
  completed_record_total: number
  partial_failed_record_total: number
  problem_record_total: number
  defect_total: number
  average_defect_count: number
}

/** GET /api/v1/workstation/qc-home/period-stats 返回的管理员近期质控统计数据。 */
export interface QcHomePeriodStatsPayload {
  scope: QcHomePeriodStatsScope
  kpis: QcHomePeriodStatsKpis
  trend_granularity: 'day' | 'hour_4' | string
  trend: QcHomePeriodTrendItem[]
  department_distribution: QcHomePeriodDepartmentItem[]
}
