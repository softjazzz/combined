import axios from 'axios'
import { STANDARD_REQUEST_TIMEOUT_MS } from '@/config/requestTimeouts'
import { apiClient, type ApiRequestConfig } from '@/services/apiService'
import type { PanoramaCaseRef } from '@/services/patient-panorama-service'
import { normalizeApiSuccess } from '@/utils/api-envelope'
import { MDT_PREPARE_PATH } from '@/utils/clinical-source'

export type { PanoramaCaseRef }
export type MdtMode = 'live' | 'replay' | 'post_discharge'
export type AnchorType = 'consultation' | 'presurg_discussion' | 'diffcase_discussion' | 'manual'

export interface PrepareRequest extends PanoramaCaseRef {
  mode?: MdtMode
  cutoff_time?: string
  anchor_type?: AnchorType
  anchor_record_id?: string | null
}

interface Anchor {
  anchor_type: AnchorType
  anchor_record_id: string | null
}

export interface PreparedCase {
  admission_time: string
  discharge_time: string | null
  department: string
  default_mode: MdtMode
  default_anchor_record_id: string | null
  anchors: Array<
    Anchor & {
      anchor_record_id: string
      record_time: string
      department: string
      is_mdt: boolean
    }
  >
  selected: { mode: MdtMode; cutoff_time: string; anchor: Anchor | null }
  source_content_hash: string
  availability: Record<'lab' | 'exam' | 'drug_order', 'available' | 'empty' | 'missing'>
  estimated_counts: {
    intensive_docs: number
    light_docs: number
    lab_items: number
    lab_rows: number
    exam_reports: number
    gaps: number
  }
  consultation_requests: Array<{ record_id: string; request_time: string; purpose: string }>
  prefill_reason: string
  default_departments: string[]
  clues: Array<{ source: string; text: string; available_at?: string | null }>
  gaps: { qc: string[]; department_checklist: string[] }
  warnings: string[]
}

export class MdtPrepareError extends Error {
  constructor(
    message: string,
    readonly status?: number,
  ) {
    super(message)
  }
}

export async function prepareMdt(input: PrepareRequest): Promise<PreparedCase> {
  if (![input.institute_id, input.patient_id, input.visit_id].every((v) => v?.trim())) {
    throw new MdtPrepareError('病例信息不完整，请重新进入病历。', 422)
  }
  const config: ApiRequestConfig = {
    params: input,
    timeout: STANDARD_REQUEST_TIMEOUT_MS,
    skipErrorToast: true,
  }
  try {
    const response = await apiClient.get(MDT_PREPARE_PATH, config)
    const result = normalizeApiSuccess<PreparedCase>(response.data)
    if (result.success && result.data?.source_content_hash && result.data.selected?.cutoff_time) {
      return result.data
    }
  } catch (error) {
    const status = axios.isAxiosError(error) ? error.response?.status : undefined
    const messages: Record<number, string> = {
      401: '请重新登录后再查看。',
      403: '无权访问此材料。',
      404: '当前环境未开放 MDT 材料准备，或病例不存在。',
      409: '临床来源已变更，请重新进入病历。',
      422: '病例时间或会诊时点无效，请核对住院时间和所选范围。',
    }
    throw new MdtPrepareError((status && messages[status]) || '准备材料失败，请稍后重试。', status)
  }
  throw new MdtPrepareError('未取得有效的取材范围，请重新加载。')
}
