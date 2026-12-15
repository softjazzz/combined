import { DISCHARGE_RECORD_TIMEOUT_MS } from '@/config/requestTimeouts'
import { apiClient, type ApiRequestConfig } from '@/services/apiService'
import { normalizeApiSuccess } from '@/utils/api-envelope'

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
  evidence: Evidence[]
}

export interface DischargeDraft {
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

interface ReviewResult {
  issues: string[]
  output?: ReviewOutput
}

async function post<T>(action: string, body: DischargeCase, signal: AbortSignal): Promise<T> {
  const config: ApiRequestConfig = { timeout: DISCHARGE_RECORD_TIMEOUT_MS, signal, skipErrorToast: true }
  const response = await apiClient.post('/api/v1/discharge-records/' + action, body, config)
  const result = normalizeApiSuccess<T>(response.data)
  if (!result.success || !result.data) throw new Error(result.message || '出院记录请求失败')
  return result.data
}

export function generateDraft(identity: DischargeCase, signal: AbortSignal) {
  return post<DischargeDraft>('generate', identity, signal)
}

export function reviewDraft(identity: DischargeCase, version: string, values: Record<string, string>, signal: AbortSignal) {
  const body = { ...identity, version, values, confirmed: true }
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
