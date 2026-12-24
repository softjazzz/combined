import type { LocationQuery, LocationQueryRaw, RouteLocationRaw } from 'vue-router'

export type WorkstationRouteTab = 'discharge' | 'ward-round' | 'mdt' | 'panorama' | 'documents'

/** 严禁写入全屏医生工作台 URL 及嵌套返回地址中的患者展示/敏感参数键 */
export const FORBIDDEN_PATIENT_QUERY_KEYS = new Set<string>([
  'name',
  'patient_name',
  'patientName',
  'sex',
  'patient_sex',
  'gender',
  'age',
  'patient_age',
  'age_year',
  'department',
  'dept',
  'dept_name',
  'admission',
  'admission_date',
  'admission_time',
  'discharge',
  'discharge_date',
  'discharge_time',
  'mr_no',
  'inpat_no',
  'id_card_no',
  'stay_days',
  'birthday',
])

const WORKSTATION_PATH_PREFIX = '/workstation-v5/patient-workstation'

function isForbiddenKey(key: string): boolean {
  return FORBIDDEN_PATIENT_QUERY_KEYS.has(key) || FORBIDDEN_PATIENT_QUERY_KEYS.has(key.toLowerCase())
}

/**
 * 清洗返回地址 from：
 * - 必须是站内相对路径（单斜杠开头，非 //）
 * - 禁止指向全屏工作台自身，避免嵌套/循环 from
 * - 移除 query 中的所有患者展示字段与嵌套 from 参数
 */
export function sanitizeWorkstationReturnPath(rawFrom?: string | null): string {
  const text = String(rawFrom || '').trim()
  if (!text || !text.startsWith('/') || text.startsWith('//')) return ''
  try {
    const parsed = new URL(text, 'http://workstation.local')
    if (parsed.pathname === WORKSTATION_PATH_PREFIX || parsed.pathname.startsWith(`${WORKSTATION_PATH_PREFIX}/`)) {
      return ''
    }
    const cleanParams = new URLSearchParams()
    parsed.searchParams.forEach((value, key) => {
      if (key === 'from' || isForbiddenKey(key)) return
      cleanParams.append(key, value)
    })
    const qs = cleanParams.toString()
    return qs ? `${parsed.pathname}?${qs}` : parsed.pathname
  } catch {
    return ''
  }
}

export interface BuildDoctorWorkstationParams {
  instituteId: string
  patientId: string
  visitId: string
  tab?: WorkstationRouteTab
  from?: string | null
}

/**
 * 构造进入全屏医生工作台的标准化路由：
 * 仅携带三键（institute_id / patient_id / visit_id）、页签与清洗后的返回路径，绝不携带任何患者展示信息。
 */
export function buildDoctorWorkstationLocation(params: BuildDoctorWorkstationParams): RouteLocationRaw {
  const query: LocationQueryRaw = {
    institute_id: params.instituteId.trim(),
    patient_id: params.patientId.trim(),
    visit_id: params.visitId.trim(),
    tab: params.tab || 'discharge',
  }
  const safeFrom = sanitizeWorkstationReturnPath(params.from)
  if (safeFrom) {
    query.from = safeFrom
  }
  return {
    name: 'WorkstationV5PatientWorkstation',
    query,
  }
}

function firstQueryValue(query: LocationQuery, key: string): string {
  const val = query[key]
  if (typeof val === 'string') return val.trim()
  if (Array.isArray(val) && typeof val[0] === 'string') return val[0].trim()
  return ''
}

/** 检测当前 URL query 是否携带遗留的患者展示参数或未清洗的嵌套 from */
export function hasLegacyPatientQueryParams(query: LocationQuery): boolean {
  for (const key of Object.keys(query)) {
    if (isForbiddenKey(key)) return true
  }
  const rawFrom = firstQueryValue(query, 'from')
  if (rawFrom && sanitizeWorkstationReturnPath(rawFrom) !== rawFrom) {
    return true
  }
  return false
}

/** 构造已剥离遗留患者展示参数的安全 query（用于地址栏就地清理，不新增历史记录） */
export function buildSanitizedWorkstationQuery(query: LocationQuery): LocationQueryRaw {
  const clean: LocationQueryRaw = {}
  const instituteId = firstQueryValue(query, 'institute_id')
  const patientId = firstQueryValue(query, 'patient_id')
  const visitId = firstQueryValue(query, 'visit_id')
  const tab = firstQueryValue(query, 'tab')
  if (instituteId) clean.institute_id = instituteId
  if (patientId) clean.patient_id = patientId
  if (visitId) clean.visit_id = visitId
  if (tab === 'discharge' || tab === 'ward-round' || tab === 'mdt' || tab === 'panorama' || tab === 'documents') {
    clean.tab = tab
  }
  const safeFrom = sanitizeWorkstationReturnPath(firstQueryValue(query, 'from'))
  if (safeFrom) {
    clean.from = safeFrom
  }
  return clean
}
