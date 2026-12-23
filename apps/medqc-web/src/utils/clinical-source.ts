import type { ClinicalSourceId, ClinicalSourceMode } from '@/api/clinicalSources'

let activeClinicalSourceMode: ClinicalSourceMode = 'fixed_donghua_cdm'
let activeCompatClinicalSource: ClinicalSourceId = 'legacy_pg'
let clinicalSourceModeInitialized = false

// 页签切换来源使用 replaceState，不触发 popstate；主动通知依赖来源的打开页面。
const sourceListeners = new Set<() => void>()
export function onClinicalSourceChange(listener: () => void) {
  sourceListeners.add(listener)
  return () => {
    sourceListeners.delete(listener)
  }
}

function notifySourceChange() {
  sourceListeners.forEach((listener) => listener())
}

function isClinicalSourceId(value: string | null | undefined): value is ClinicalSourceId {
  return value === 'legacy_pg' || value === 'independent_cdm'
}

export function isClinicalSourceModeInitialized(): boolean {
  return clinicalSourceModeInitialized
}

export function setClinicalSourceMode(
  mode?: ClinicalSourceMode,
  activeSource?: ClinicalSourceId,
): void {
  clinicalSourceModeInitialized = true
  activeClinicalSourceMode = mode === 'legacy_compat' ? 'legacy_compat' : 'fixed_donghua_cdm'
  if (activeClinicalSourceMode === 'legacy_compat' && isClinicalSourceId(activeSource)) {
    activeCompatClinicalSource = activeSource
  }
  notifySourceChange()
}

export function resetClinicalSourceMode(): void {
  clinicalSourceModeInitialized = false
  activeClinicalSourceMode = 'fixed_donghua_cdm'
  activeCompatClinicalSource = 'legacy_pg'
  notifySourceChange()
}

const ORDINARY_CLINICAL_API_RE =
  /^\/api\/(?:v1\/)?(?:medical-records|emr|discharge-records|records|qc\/sichuan)(?:\/|$)/u
const FALLBACK_AWARE_CLINICAL_API_RE =
  /^\/api\/v1\/(?:workstation|frontpage-qc|quality-reports|core-system-reports|custom-qc\/workspace)(?:\/|\?|$)/u

export const MDT_PATH = '/api/v1/mdt-materials'
export const MDT_PREPARE_PATH = MDT_PATH + '/prepare'

export function isMdtRequest(url?: string): boolean {
  const path = url?.split('?')[0]
  return path === MDT_PATH || Boolean(path?.startsWith(MDT_PATH + '/'))
}

function isMdtClinicalRequest(url: string, method: string) {
  const path = url.split('?')[0]
  if (!isMdtRequest(path)) return false
  const suffix = path.slice(MDT_PATH.length)
  if (method === 'POST' && (!suffix || suffix === '/suggestions')) return true
  if (method === 'GET' && (!suffix || suffix === '/prepare' || /^\/jobs\/[\w-]{1,128}$/u.test(suffix)))
    return true
  if (/^\/(?:prepare|jobs|suggestions)(?:\/|$)/u.test(suffix)) return false
  if (method === 'PATCH') return /^\/[\w-]{1,128}\/blocks\/[\w-]{1,128}$/u.test(suffix)
  if (method === 'POST')
    return /^\/[\w-]{1,128}\/(?:alerts\/acknowledge|sections\/confirm|review|archive)$/u.test(suffix)
  return method === 'GET' && /^\/[\w-]{1,128}(?:\/(?:evidence|replay-comparison|export))?$/u.test(suffix)
}

/** 普通病历默认固定东华；仅在后端显式开启 legacy_compat 时按页签来源透传；历史任务和已登记材料由后端专用路径解析。 */
export function clinicalSourceForRequest(
  url?: string,
  method = 'GET',
  params?: Record<string, unknown>,
): string | undefined {
  if (!url || typeof window === 'undefined') return undefined
  const isOrdinaryClinicalPath =
    ORDINARY_CLINICAL_API_RE.test(url) || isMdtClinicalRequest(url, method.toUpperCase())
  const isFallbackAwareClinicalPath = FALLBACK_AWARE_CLINICAL_API_RE.test(url)
  if (!isOrdinaryClinicalPath && !isFallbackAwareClinicalPath) return undefined
  const request = new URL(url, window.location.origin)
  const hasJobIdParam = Boolean(
    params && typeof params === 'object' && String(params.job_id ?? '').trim(),
  )
  if (isOrdinaryClinicalPath) {
    if (
      method.toUpperCase() === 'GET' &&
      [
        '/api/v1/qc/sichuan/workspace/rule-sets',
        '/api/v1/qc/sichuan/workspace/batch-jobs',
      ].includes(request.pathname)
    ) {
      return undefined
    }
    if (
      request.pathname === '/api/v1/discharge-records/style-profiles' ||
      request.pathname.startsWith('/api/v1/discharge-records/style-profiles/')
    ) {
      return undefined
    }
    if (
      request.pathname.includes('/workspace/batch-jobs/') ||
      request.searchParams.has('job_id') ||
      hasJobIdParam
    ) {
      return undefined
    }
  }
  if (window.location.pathname.includes('customer-sample-validation')) return undefined
  if (activeClinicalSourceMode === 'legacy_compat') {
    const pageSource = new URLSearchParams(window.location.search).get('source_id')
    return isClinicalSourceId(pageSource) ? pageSource : activeCompatClinicalSource
  }
  if (isFallbackAwareClinicalPath) {
    // 默认 fixed_donghua_cdm 模式下，workstation / frontpage-qc / quality-reports / core-system-reports / custom-qc/workspace 不强加未请求 header，
    // 以保留本地无 CDM 时的 legacy_snapshot 安全回退；仅当 URL 显式指定 independent_cdm 时透传。
    const requestSource = request.searchParams.get('source_id')
    const pageSource = new URLSearchParams(window.location.search).get('source_id')
    if (
      requestSource === 'independent_cdm' ||
      (!requestSource && pageSource === 'independent_cdm')
    ) {
      return 'independent_cdm'
    }
    return undefined
  }
  return 'independent_cdm'
}

export function setPageClinicalSource(source: string): void {
  const url = new URL(window.location.href)
  if (url.pathname.includes('customer-sample-validation') || url.searchParams.has('job_id')) return
  const target: ClinicalSourceId =
    activeClinicalSourceMode === 'legacy_compat' && isClinicalSourceId(source)
      ? source
      : 'independent_cdm'
  if (activeClinicalSourceMode === 'legacy_compat') {
    activeCompatClinicalSource = target
  }
  url.searchParams.set('source_id', target)
  window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`)
  notifySourceChange()
}

const CLINICAL_SOURCE_ERROR_MESSAGES: Record<string, string> = {
  clinical_source_disabled:
    '当前临床数据源未启用，无法读取该病历。请先在「数据源配置」中启用东华 CDM，或使用已登记的样本病历入口。',
  ordinary_source_fixed_donghua_cdm:
    '当前部署已固定使用东华 CDM 数据源，不能切换至原有数据源。',
  clinical_source_credentials_unavailable:
    '临床数据源访问凭据不可用，请联系管理员核查服务端配置。',
  clinical_source_configuration_unavailable:
    '临床数据源配置暂不可用，请稍后重试或联系管理员。',
  clinical_source_configuration_invalid:
    '临床数据源配置无效，请联系管理员核查数据源设置。',
  clinical_source_selection_conflict:
    '临床数据源选择参数冲突，请刷新页面后重试。',
  unknown_clinical_source:
    '所选临床数据源无效，请刷新页面后重试。',
  clinical_material_identity_not_registered:
    '当前样本病历尚未完成本地材料登记，无法直接读取，请先同步或选择已登记样本。',
  clinical_material_identity_incomplete:
    '病历三键身份信息不完整，无法读取临床材料。',
  clinical_material_identity_unavailable:
    '当前病历材料身份不可用，请返回列表重新打开。',
}

/** 将后端临床数据源英文错误码转为面向医生的中文说明；非已知错误码原样透传。 */
export function formatClinicalSourceErrorMessage(rawMessage: string): string {
  const key = rawMessage.trim()
  return CLINICAL_SOURCE_ERROR_MESSAGES[key] ?? rawMessage
}
