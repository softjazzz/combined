import { SICHUAN_WORKSPACE_QUERY_TIMEOUT_MS } from '@/config/requestTimeouts'
import { ApiService } from '@/services/apiService'
import { extractApiErrorMessageFromError, normalizeApiSuccess } from '@/utils/api-envelope'

export interface RemediationCopyServiceResult<T> {
  success: boolean
  data?: T
  message?: string
  status?: number
}

export interface Luxian0609RemediationCopySettings {
  enabled: boolean
  source: 'file' | 'environment' | string
  revision: number
  updated_at: string | null
  updated_by: string | null
  can_manage: boolean
}

export type RemediationCopyMode =
  | 'copy_supplement'
  | 'verify_then_copy'
  | 'copy_verified_facts'
  | 'guidance_only'
  | 'data_gap_verify'
  | 'none'

export type RemediationCopyGroup = 'A' | 'B' | 'C' | 'D' | ''

export interface RemediationCopyEvidenceLink {
  source_ref?: string
  source_type?: string
  source_label?: string
  record_time?: string
  field_path?: string
  excerpt?: string
}

export interface RemediationCopyVerifiedFact {
  key: string
  label: string
  value: string
  source_ref?: string
  source_label?: string
  record_time?: string
  doubtful?: boolean
  doubt_reason?: string
}

export interface RemediationCopyCandidate {
  id: string
  label: string
  summary?: string
  copy_fragment: string
  selected_by_default?: boolean
  source_ref?: string
  source_label?: string
  record_time?: string
  fields?: RemediationCopyVerifiedFact[]
  warnings?: string[]
}

export interface RemediationCopyComparisonRow {
  field_label: string
  left_label: string
  left_value: string
  right_label: string
  right_value: string
  third_label?: string
  third_value?: string
  conflict?: boolean
}

export interface RemediationCopyConfirmFieldOption {
  value: string
  label: string
}

export interface RemediationCopyConfirmField {
  key: string
  label: string
  kind: 'text' | 'select' | 'opinion_status' | string
  required?: boolean
  placeholder?: string
  default_value?: string
  options?: RemediationCopyConfirmFieldOption[]
  reason_required_when?: string
  reason_placeholder?: string
  source_text?: string
  source_ref?: string
}

export interface RemediationCopyTemplate {
  kind: 'static' | 'candidate_join' | 'opinion_list' | 'field_assembly' | string
  prefix?: string
  suffix?: string
  separator?: string
  base_text?: string
  template?: string
}

export interface RemediationCopyDataGapGuidance {
  proved_facts: string[]
  missing_items: string[]
  verify_locations: string[]
  coverage_unproven_notice?: string
}

export interface Luxian0609RemediationCopyPayload {
  schema_version: string
  enabled: boolean
  available: boolean
  reason?: string
  rule_id: string
  rule_group: RemediationCopyGroup | string
  status: string
  reason_code?: string
  mode: RemediationCopyMode | string
  can_copy: boolean
  copy_button_label?: string
  copy_blocked_reason?: string
  target_location?: string
  guidance?: string
  guidance_action_label?: string
  evidence_links: RemediationCopyEvidenceLink[]
  verified_facts: RemediationCopyVerifiedFact[]
  candidates: RemediationCopyCandidate[]
  selection_mode?: 'none' | 'single' | 'multiple' | string
  comparison_rows: RemediationCopyComparisonRow[]
  confirm_fields: RemediationCopyConfirmField[]
  copy_template?: RemediationCopyTemplate | null
  data_gap_guidance?: RemediationCopyDataGapGuidance | null
  warnings: string[]
  snippet_only_notice?: string
  clipboard_notice?: string
  material_source?: 'frozen_job_snapshot' | 'saved_result_only' | 'none' | string
  job_id?: string
}

export interface Luxian0609RemediationCopyRequest {
  rule_id: string
  institute_id?: string
  patient_id?: string
  visit_id?: string
  job_id?: string
  record_ref?: string
  result_view?: 'latest' | 'previous_valid' | 'job'
}

type ErrorResponseLike = {
  response?: { status?: unknown }
} | null

function toErrorStatus(error: unknown): number | undefined {
  const status = (error as ErrorResponseLike)?.response?.status
  return typeof status === 'number' ? status : undefined
}

async function requestCopyEnvelope<T>(
  config: Parameters<typeof ApiService.requestRaw>[0],
  fallbackMessage: string,
): Promise<RemediationCopyServiceResult<T>> {
  try {
    const response = await ApiService.requestRaw<T>(config)
    const normalized = normalizeApiSuccess<T>(response.data)
    return {
      success: normalized.success,
      data: normalized.data,
      message: normalized.message,
    }
  } catch (error) {
    return {
      success: false,
      message: extractApiErrorMessageFromError(error, fallbackMessage),
      status: toErrorStatus(error),
    }
  }
}

export async function getLuxian0609RemediationCopySettings(options?: {
  signal?: AbortSignal
}): Promise<RemediationCopyServiceResult<Luxian0609RemediationCopySettings>> {
  return requestCopyEnvelope<Luxian0609RemediationCopySettings>(
    {
      method: 'GET',
      url: '/api/v1/qc/sichuan/workspace/remediation-copy/settings',
      timeout: SICHUAN_WORKSPACE_QUERY_TIMEOUT_MS,
      skipErrorToast: true,
      ...(options?.signal ? { signal: options.signal } : {}),
    },
    '读取修改建议与一键复制开关状态失败',
  )
}

import {
  buildRemediationCopyCacheKey,
  clearLuxian0609RemediationCopyCache,
  getCachedRemediationCopyResult,
  getInFlightRemediationCopyRequest,
  getRemediationCopyCacheGeneration,
  setCachedRemediationCopyResult,
  setInFlightRemediationCopyRequest,
} from './luxian-remediation-copy-cache'

export { clearLuxian0609RemediationCopyCache }

export async function updateLuxian0609RemediationCopySettings(
  payload: {
    enabled: boolean
    expected_revision?: number
  },
  options?: {
    signal?: AbortSignal
  },
): Promise<RemediationCopyServiceResult<Luxian0609RemediationCopySettings>> {
  const result = await requestCopyEnvelope<Luxian0609RemediationCopySettings>(
    {
      method: 'PUT',
      url: '/api/v1/qc/sichuan/workspace/remediation-copy/settings',
      data: payload,
      timeout: SICHUAN_WORKSPACE_QUERY_TIMEOUT_MS,
      skipErrorToast: true,
      ...(options?.signal ? { signal: options.signal } : {}),
    },
    '更新修改建议与一键复制开关失败',
  )
  if (result.success) {
    clearLuxian0609RemediationCopyCache()
  }
  return result
}

/**
 * 读取单条 LX0609 规则的只读修改建议与一键复制辅助结构。
 * 不修改质控判定、不触发重跑、不写回病历系统。
 * 内置短时只读缓存与并发去重，在开关变更或账号切换时自动失效。
 */
export async function requestLuxian0609RemediationCopy(
  payload: Luxian0609RemediationCopyRequest,
  options?: {
    signal?: AbortSignal
    bypassCache?: boolean
    cacheScopeKey?: string
  },
): Promise<RemediationCopyServiceResult<Luxian0609RemediationCopyPayload>> {
  const bypassCache = Boolean(options?.bypassCache)
  const key = buildRemediationCopyCacheKey(payload, options?.cacheScopeKey)

  if (!bypassCache) {
    const cached = getCachedRemediationCopyResult(key)
    if (cached) {
      return cached
    }
    const existing = getInFlightRemediationCopyRequest(key)
    if (existing) {
      return existing
    }
  }

  const generation = getRemediationCopyCacheGeneration()
  const task = requestCopyEnvelope<Luxian0609RemediationCopyPayload>(
    {
      method: 'POST',
      url: '/api/v1/qc/sichuan/workspace/remediation-copy',
      data: payload,
      timeout: SICHUAN_WORKSPACE_QUERY_TIMEOUT_MS,
      skipErrorToast: true,
      ...(bypassCache && options?.signal ? { signal: options.signal } : {}),
    },
    '获取修改建议辅助内容失败',
  ).then((result) => {
    if (!bypassCache && result.success && result.data?.enabled === true) {
      setCachedRemediationCopyResult(key, result, generation)
    }
    return result
  })

  if (!bypassCache) {
    setInFlightRemediationCopyRequest(key, task)
  }

  return task
}
