import { DISCHARGE_RECORD_TIMEOUT_MS } from '@/config/requestTimeouts'
import { apiClient, type ApiRequestConfig } from '@/services/apiService'
import { normalizeApiSuccess } from '@/utils/api-envelope'

export type DischargeModel = 'qwen4-35b-a3b' | 'qwen3.8-flash'

export interface DischargeCase {
  institute_id: string
  patient_id: string
  visit_id: string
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
    event_summary?: { total: number; covered: number; ambiguous: number; missing: number; conflict?: number }
  }
  can_review: boolean
  version: string
  fields: DraftField[]
  warnings: string[]
  blockers: string[]
}

export interface ReviewOutput {
  text: string
  docx: string
  pdf: string
}

export interface CheckResult {
  pending?: string[]
  issues: string[]
  check_id: string
  tasks: Record<string, string>
  event_timeline?: EventTimelineItem[]
}

export interface CheckRequest extends DischargeCase {
  version: string
  values: Record<string, string>
  medication_decision: 'verify' | 'none' | 'pending'
  none_reason: string
}

interface ReviewResult {
  issues: string[]
  output?: ReviewOutput
}

async function post<T>(action: string, body: DischargeCase & { model?: DischargeModel }, signal: AbortSignal): Promise<T> {
  const config: ApiRequestConfig = { timeout: DISCHARGE_RECORD_TIMEOUT_MS, signal, skipErrorToast: true }
  const response = await apiClient.post('/api/v1/discharge-records/' + action, body, config)
  const result = normalizeApiSuccess<T>(response.data)
  if (!result.success || !result.data) throw new Error(result.message || '出院记录请求失败')
  return result.data
}

export function generateDraft(identity: DischargeCase, signal: AbortSignal, model?: DischargeModel) {
  return post<DischargeDraft>('generate', model ? { ...identity, model } : identity, signal)
}

export function checkDraft(body: CheckRequest, signal: AbortSignal) {
  return post<CheckResult>('check', body, signal)
}

export function reviewDraft(request: CheckRequest, checkId: string, acknowledged: string[], signal: AbortSignal) {
  const body = { ...request, confirmed: true, check_id: checkId, acknowledged }
  return post<ReviewResult>('review', body, signal)
}

export function downloadReviewed(output: ReviewOutput, format: 'pdf' | 'docx') {
  const bytes = Uint8Array.from(atob(output[format]), (char) => char.charCodeAt(0))
  const type = format === 'pdf' ? 'application/pdf' : 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
  const url = URL.createObjectURL(new Blob([bytes], { type }))
  const link = document.createElement('a')
  link.href = url
  link.download = '出院记录.' + format
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
