import { DISCHARGE_RECORD_TIMEOUT_MS } from '@/config/requestTimeouts'
import { apiClient, type ApiRequestConfig } from '@/services/apiService'
import type { DischargeModel } from '@/services/discharge-records'
import { normalizeApiSuccess } from '@/utils/api-envelope'

export type StyleDetailLevel = 'concise' | 'standard' | 'detailed'

export interface StyleSections {
  entry: string
  course: string
  condition: string
  advice: string
}

export interface StyleDefaultProfile {
  detail_level: StyleDetailLevel
  sections: StyleSections
  focus_keywords: string[]
  updated_at?: string | null
}

export interface DepartmentStyleProfile extends StyleDefaultProfile {
  profile_key: string
  display_name: string
  aliases: string[]
  enabled: boolean
}

export interface StyleCatalogResponse {
  revision: number
  updated_at: string | null
  default_profile: StyleDefaultProfile | null
  departments: Record<string, DepartmentStyleProfile>
  builtin_default: StyleDefaultProfile
}

export interface StyleDefaultUpdatePayload {
  detail_level: StyleDetailLevel
  sections: StyleSections
  focus_keywords: string[]
  expected_revision?: number | null
}

export interface DepartmentStyleUpsertPayload extends StyleDefaultUpdatePayload {
  display_name: string
  aliases: string[]
  enabled: boolean
}

export interface StyleExtractPayload {
  department_name: string
  examples: string[]
  model?: DischargeModel
}

export interface StyleExtractResponse {
  draft: {
    detail_level: StyleDetailLevel
    sections: StyleSections
    focus_keywords: string[]
  }
  warnings: string[]
  model: DischargeModel
  example_count: number
}

const BASE = '/api/v1/discharge-records/style-profiles'

function unwrap<T>(payload: unknown, fallbackMessage: string): T {
  const result = normalizeApiSuccess<T>(payload)
  if (!result.success || !result.data) {
    throw new Error(result.message || fallbackMessage)
  }
  return result.data
}

function extractAxiosErrorMessage(error: unknown, fallback: string): Error {
  const err = error as {
    response?: {
      data?: { detail?: string | Array<{ msg?: string }>; message?: string }
    }
    message?: string
  }
  const rawDetail = err?.response?.data?.detail
  let detail = ''
  if (typeof rawDetail === 'string') {
    detail = rawDetail.trim()
  } else if (Array.isArray(rawDetail)) {
    detail = rawDetail
      .map((item) => (typeof item?.msg === 'string' ? item.msg.trim() : ''))
      .filter(Boolean)
      .join('；')
  }
  const resolved = detail || err?.response?.data?.message || err?.message
  return new Error(typeof resolved === 'string' && resolved.trim() ? resolved.trim() : fallback)
}

export async function fetchStyleProfiles(): Promise<StyleCatalogResponse> {
  try {
    const config: ApiRequestConfig = { skipErrorToast: true }
    const response = await apiClient.get(BASE, config)
    return unwrap<StyleCatalogResponse>(response.data, '加载科室写法配置失败')
  } catch (error) {
    throw extractAxiosErrorMessage(error, '加载科室写法配置失败')
  }
}

export async function saveDefaultStyleProfile(
  payload: StyleDefaultUpdatePayload,
): Promise<StyleCatalogResponse> {
  try {
    const config: ApiRequestConfig = { skipErrorToast: true }
    const response = await apiClient.put(`${BASE}/default`, payload, config)
    return unwrap<StyleCatalogResponse>(response.data, '保存全院默认写法失败')
  } catch (error) {
    throw extractAxiosErrorMessage(error, '保存全院默认写法失败')
  }
}

export async function upsertDepartmentStyleProfile(
  profileKey: string,
  payload: DepartmentStyleUpsertPayload,
): Promise<StyleCatalogResponse> {
  try {
    const config: ApiRequestConfig = { skipErrorToast: true }
    const response = await apiClient.put(
      `${BASE}/${encodeURIComponent(profileKey)}`,
      payload,
      config,
    )
    return unwrap<StyleCatalogResponse>(response.data, '保存科室写法配置失败')
  } catch (error) {
    throw extractAxiosErrorMessage(error, '保存科室写法配置失败')
  }
}

export async function deleteDepartmentStyleProfile(
  profileKey: string,
  expectedRevision?: number | null,
): Promise<StyleCatalogResponse> {
  try {
    const config: ApiRequestConfig = {
      skipErrorToast: true,
      params:
        typeof expectedRevision === 'number' ? { expected_revision: expectedRevision } : undefined,
    }
    const response = await apiClient.delete(`${BASE}/${encodeURIComponent(profileKey)}`, config)
    return unwrap<StyleCatalogResponse>(response.data, '删除科室写法配置失败')
  } catch (error) {
    throw extractAxiosErrorMessage(error, '删除科室写法配置失败')
  }
}

export async function extractStyleProfile(
  payload: StyleExtractPayload,
): Promise<StyleExtractResponse> {
  try {
    const config: ApiRequestConfig = {
      timeout: DISCHARGE_RECORD_TIMEOUT_MS,
      skipErrorToast: true,
    }
    const response = await apiClient.post(`${BASE}/extract`, payload, config)
    return unwrap<StyleExtractResponse>(response.data, '从优秀病历提炼写法失败')
  } catch (error) {
    throw extractAxiosErrorMessage(error, '从优秀病历提炼写法失败')
  }
}
