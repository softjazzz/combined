import axios from 'axios'
import { getActivePinia } from 'pinia'
import {
  PATIENT_PANORAMA_SKELETON_TIMEOUT_MS,
  PATIENT_PANORAMA_SUMMARY_TIMEOUT_MS,
} from '@/config/requestTimeouts'
import { apiClient, type ApiRequestConfig } from '@/services/apiService'
import { useAuthStore } from '@/stores/auth'
import { extractApiErrorMessageFromError, normalizeApiSuccess } from '@/utils/api-envelope'

export const PANORAMA_NOTICE_TEXT = 'AI 辅助提炼，仅供参考，请以原始病历为准'

export const PANORAMA_READ_ROLES = new Set([
  'admin',
  'super_admin',
  'sync_admin',
  'qc_manager',
  'dept_qc',
  'dept_director',
  'doctor',
])

export function canViewPatientPanorama(roles?: readonly string[] | null): boolean {
  if (!Array.isArray(roles) || roles.length === 0) return false
  return roles.some((role) => PANORAMA_READ_ROLES.has(String(role || '').trim().toLowerCase()))
}

export function canActiveUserViewPatientPanorama(): boolean {
  if (!getActivePinia()) return false
  return canViewPatientPanorama(useAuthStore().userRoles)
}

export type PanoramaSummaryStatus =
  | 'cached'
  | 'pending'
  | 'ready'
  | 'failed'
  | 'unavailable'
  | 'privacy_blocked'

export type PanoramaRoleKey = 'handover' | 'chief_round' | 'mdt'

export type PanoramaDiagnosisStatus = 'suspected' | 'confirmed' | 'ruled_out' | 'complication'

export interface PanoramaCaseRef {
  institute_id: string
  patient_id: string
  visit_id: string
}

export interface PanoramaHeader {
  department: string
  admission_date: string
  discharge_date: string
  hospitalization_days: number
  hospitalization_status: 'in_hospital' | 'discharged' | string
  document_count: number
  key_event_count: number
  confirmed_defect_count: number | null
}

export interface PanoramaEvent {
  event_id: string
  document_id: string
  document_type: string
  category: string
  category_label: string
  title: string
  time: string
  snippet: string
  defect_count: number
  defect_rule_ids: string[]
}

export interface PanoramaDayBucket {
  day_key: string
  day_index: number | null
  date: string
  label: string
  is_untimed: boolean
  events: PanoramaEvent[]
}

export interface PanoramaDeterministicDiagnosis {
  stage: 'admission' | 'course' | 'discharge' | string
  label: string
  diagnosis: string
  date: string
  source_doc_ids: string[]
}

export interface PanoramaQcDefect {
  rule_id: string
  rule_name: string
  finding: string
  source_doc_ids: string[]
}

export interface PanoramaQcSummary {
  available: boolean
  confirmed_defect_count: number
  defects: PanoramaQcDefect[]
}

export interface PanoramaDiagnosisEvolutionItem {
  stage_label: string
  diagnosis: string
  status: PanoramaDiagnosisStatus | string
  reasoning: string
  date: string
  source_doc_ids: string[]
}

export interface PanoramaDayHighlight {
  day_key: string
  headline: string
  key_changes: string[]
  source_doc_ids: string[]
}

export interface PanoramaSourcedPoint {
  text: string
  source_doc_ids: string[]
}

export interface PanoramaRoleViews {
  handover: {
    title: string
    current_status: string
    watch_points: PanoramaSourcedPoint[]
    pending_actions: PanoramaSourcedPoint[]
  }
  chief_round: {
    title: string
    course_trajectory: string
    treatment_response: string
    risk_alerts: PanoramaSourcedPoint[]
  }
  mdt: {
    title: string
    case_brief: string
    key_dilemmas: PanoramaSourcedPoint[]
    discussion_points: PanoramaSourcedPoint[]
  }
}

export interface PanoramaAiSummary {
  one_line_summary: string
  diagnosis_evolution: PanoramaDiagnosisEvolutionItem[]
  day_highlights: PanoramaDayHighlight[]
  role_views: PanoramaRoleViews
}

export interface PanoramaSkeletonData {
  schema_version: string
  case_ref: PanoramaCaseRef
  can_prepare_mdt?: boolean
  header: PanoramaHeader
  content_hash: string
  summary_status: PanoramaSummaryStatus
  generated_at?: string | null
  can_force_refresh: boolean
  days: PanoramaDayBucket[]
  deterministic_diagnoses: PanoramaDeterministicDiagnosis[]
  qc_summary: PanoramaQcSummary | null
  ai_summary: PanoramaAiSummary | null
}

export interface PanoramaSummaryData {
  schema_version: string
  content_hash: string
  summary_status: PanoramaSummaryStatus
  generated_at: string | null
  cache_hit: boolean
  notice: string
  error_message: string | null
  ai_summary: PanoramaAiSummary | null
}

export interface PanoramaOpenDocumentPayload {
  documentId: string
  documentType?: string
}

export interface PanoramaServiceResult<T> {
  success: boolean
  data?: T
  message?: string
  status?: number
  aborted?: boolean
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

export async function fetchPatientPanoramaSkeleton(
  params: { visitId: string; instituteId?: string; patientId?: string },
  options: { signal?: AbortSignal } = {},
): Promise<PanoramaServiceResult<PanoramaSkeletonData>> {
  const visitId = String(params.visitId || '').trim()
  if (!visitId) {
    return { success: false, message: '缺少 visit_id，无法加载 AI 病历速读' }
  }
  const query: Record<string, string> = {}
  const instituteId = String(params.instituteId || '').trim()
  const patientId = String(params.patientId || '').trim()
  if (instituteId) query.institute_id = instituteId
  if (patientId) query.patient_id = patientId

  try {
    const config: ApiRequestConfig = {
      params: query,
      timeout: PATIENT_PANORAMA_SKELETON_TIMEOUT_MS,
      signal: options.signal,
      skipErrorToast: true,
    }
    const response = await apiClient.get(
      `/api/v1/patient-panorama/${encodeURIComponent(visitId)}/skeleton`,
      config,
    )
    const normalized = normalizeApiSuccess<PanoramaSkeletonData>(response.data)
    if (!normalized.success || !normalized.data) {
      return {
        success: false,
        message: normalized.message || '加载病历速读骨架失败',
        status: response.status,
      }
    }
    return { success: true, data: normalized.data, status: response.status }
  } catch (error) {
    if (isAbortError(error)) {
      return { success: false, aborted: true }
    }
    return {
      success: false,
      status: extractHttpStatus(error),
      message: extractApiErrorMessageFromError(error, '加载病历速读骨架失败'),
    }
  }
}

export async function generatePatientPanoramaSummary(
  params: {
    visitId: string
    instituteId?: string
    patientId?: string
    forceRefresh?: boolean
  },
  options: { signal?: AbortSignal } = {},
): Promise<PanoramaServiceResult<PanoramaSummaryData>> {
  const visitId = String(params.visitId || '').trim()
  if (!visitId) {
    return { success: false, message: '缺少 visit_id，无法提炼 AI 病历速读' }
  }

  try {
    const config: ApiRequestConfig = {
      timeout: PATIENT_PANORAMA_SUMMARY_TIMEOUT_MS,
      signal: options.signal,
      skipErrorToast: true,
    }
    const response = await apiClient.post(
      `/api/v1/patient-panorama/${encodeURIComponent(visitId)}/summary`,
      {
        institute_id: String(params.instituteId || '').trim(),
        patient_id: String(params.patientId || '').trim(),
        force_refresh: Boolean(params.forceRefresh),
      },
      config,
    )
    const normalized = normalizeApiSuccess<PanoramaSummaryData>(response.data)
    if (!normalized.success || !normalized.data) {
      return {
        success: false,
        message: normalized.message || 'AI 提炼失败',
        status: response.status,
      }
    }
    return { success: true, data: normalized.data, status: response.status }
  } catch (error) {
    if (isAbortError(error)) {
      return { success: false, aborted: true }
    }
    return {
      success: false,
      status: extractHttpStatus(error),
      message: extractApiErrorMessageFromError(error, 'AI 提炼请求失败'),
    }
  }
}

export function formatPanoramaTimestamp(isoString?: string | null): string {
  const raw = String(isoString || '').trim()
  if (!raw) return ''
  const match = raw.match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})/)
  if (match) {
    return `${match[2]}-${match[3]} ${match[4]}:${match[5]}`
  }
  return raw.slice(0, 16)
}

export function formatShortMonthDay(dateString?: string | null): string {
  const raw = String(dateString || '').trim()
  if (!raw) return ''
  const match = raw.match(/^\d{4}-(\d{2}-\d{2})/)
  return match ? match[1] : raw
}

/**
 * 构造零 PHI 纯文本角色汇报稿（仅含脱敏后的 AI 临床要点，严禁拼接患者姓名、住院号或病案号）。
 */
export function buildPlainTextRoleReport(
  roleKey: PanoramaRoleKey,
  roleViews?: PanoramaRoleViews | null,
): string {
  if (!roleViews) return ''
  const formatBullets = (items: PanoramaSourcedPoint[] | undefined) => {
    const cleaned = (items || [])
      .map((item) => String(item?.text || '').trim())
      .filter(Boolean)
    return cleaned.length > 0 ? cleaned.map((text) => `- ${text}`).join('\n') : '- 暂无'
  }

  if (roleKey === 'handover') {
    const view = roleViews.handover
    return [
      `【${view?.title || '交接班 1 分钟速览'}】`,
      `当前状态：${String(view?.current_status || '').trim() || '暂无'}`,
      '关注点：',
      formatBullets(view?.watch_points),
      '待跟进：',
      formatBullets(view?.pending_actions),
      `（${PANORAMA_NOTICE_TEXT}）`,
    ].join('\n')
  }

  if (roleKey === 'chief_round') {
    const view = roleViews.chief_round
    return [
      `【${view?.title || '主任查房摘要'}】`,
      `病情走向：${String(view?.course_trajectory || '').trim() || '暂无'}`,
      `治疗反应：${String(view?.treatment_response || '').trim() || '暂无'}`,
      '风险警示：',
      formatBullets(view?.risk_alerts),
      `（${PANORAMA_NOTICE_TEXT}）`,
    ].join('\n')
  }

  const view = roleViews.mdt
  return [
    `【${view?.title || 'MDT 会诊汇报稿'}】`,
    `病例核心摘要：${String(view?.case_brief || '').trim() || '暂无'}`,
    '诊疗难点：',
    formatBullets(view?.key_dilemmas),
    '拟请讨论问题：',
    formatBullets(view?.discussion_points),
    `（${PANORAMA_NOTICE_TEXT}）`,
  ].join('\n')
}
