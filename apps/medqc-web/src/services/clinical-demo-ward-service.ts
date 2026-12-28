import { apiClient } from '@/services/apiService'
import { extractApiErrorMessageFromError, unwrapApiEnvelope } from '@/utils/api-envelope'
import type { ClinicalDemoMode, ClinicalDemoSourceId } from '@/utils/clinical-demo-ward'

export const CLINICAL_DEMO_WARD_API_BASE = '/api/v1/clinical-demo-ward'

export interface DemoTimelineMilestone {
  demo_clock: string
  day_label: string
  summary: string
}

export interface DemoWardSummary {
  ward_id: string
  ward_name: string
  department: string
  description: string
  default_demo_clock: string
  min_demo_clock: string
  max_demo_clock: string
  case_count: number
  timeline_milestones: DemoTimelineMilestone[]
}

export interface DemoActiveSession {
  demo_mode: ClinicalDemoMode
  source_id: ClinicalDemoSourceId | null
  state_source_id: string | null
  ward_id: string
  demo_clock: string
  active_milestone: DemoTimelineMilestone | null
}

export interface DemoHistoricalSourceInfo {
  available: boolean
  source_kind?: string
  reason_code: string
  message: string
  pack_name?: string
  wards: DemoWardSummary[]
}

export interface ClinicalDemoWardStatusResponse {
  allowed: boolean
  banner_text: string
  active_session: DemoActiveSession
  standard_wards: DemoWardSummary[]
  historical_source: DemoHistoricalSourceInfo
  advanced_from?: string
  advanced_to?: string
  at_max_bound?: boolean
  reset_deleted?: {
    patient_states: number
    todos: number
    daily_note_drafts: number
    discharge_drafts: number
    mdt_materials: number
  }
}

export interface UpdateDemoSessionPayload {
  demo_mode: ClinicalDemoMode
  ward_id?: string | null
  demo_clock?: string | null
}

export interface AdvanceDemoDayPayload {
  days?: number
  demo_mode?: 'standard' | 'historical'
  ward_id?: string | null
  current_clock?: string | null
}

export interface ResetDemoWardPayload {
  demo_mode?: 'standard' | 'historical'
  ward_id?: string | null
}

export async function fetchClinicalDemoWardStatus(): Promise<ClinicalDemoWardStatusResponse> {
  const res = await apiClient.get(`${CLINICAL_DEMO_WARD_API_BASE}/status`)
  return unwrapApiEnvelope<ClinicalDemoWardStatusResponse>(res.data)
}

export async function updateClinicalDemoWardSession(
  payload: UpdateDemoSessionPayload,
): Promise<ClinicalDemoWardStatusResponse> {
  const res = await apiClient.put(`${CLINICAL_DEMO_WARD_API_BASE}/session`, payload)
  return unwrapApiEnvelope<ClinicalDemoWardStatusResponse>(res.data)
}

export async function advanceClinicalDemoWardDay(
  payload: AdvanceDemoDayPayload = { days: 1 },
): Promise<ClinicalDemoWardStatusResponse> {
  const res = await apiClient.post(`${CLINICAL_DEMO_WARD_API_BASE}/advance-day`, payload)
  return unwrapApiEnvelope<ClinicalDemoWardStatusResponse>(res.data)
}

export async function resetClinicalDemoWard(
  payload: ResetDemoWardPayload = {},
): Promise<ClinicalDemoWardStatusResponse> {
  const res = await apiClient.post(`${CLINICAL_DEMO_WARD_API_BASE}/reset`, payload)
  return unwrapApiEnvelope<ClinicalDemoWardStatusResponse>(res.data)
}

export function extractDemoWardErrorMessage(err: unknown, fallback: string): string {
  return extractApiErrorMessageFromError(err, fallback)
}
