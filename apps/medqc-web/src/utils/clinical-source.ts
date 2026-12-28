import type { ClinicalSourceId, ClinicalSourceMode } from '@/api/clinicalSources'
import {
  clearClinicalDemoWardContext,
  getClinicalDemoWardContext,
  isUrlAllowedForClinicalDemoWard,
  onClinicalDemoWardChange,
} from './clinical-demo-ward'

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

// 演示病区模式/病区/演示时钟变更时，同步通知所有依赖临床数据源的视图清空旧缓存并重新取材。
onClinicalDemoWardChange(() => {
  notifySourceChange()
})

function isClinicalSourceId(value: string | null | undefined): value is ClinicalSourceId {
  return value === 'legacy_pg' || value === 'independent_cdm'
}

function readUrlClinicalSource(): ClinicalSourceId | null {
  if (typeof window === 'undefined') return null
  const raw = new URLSearchParams(window.location.search).get('source_id')
  return isClinicalSourceId(raw) ? raw : null
}

/** 同步浏览器 URL 中的 source_id（如前进/后退或路由 query 变更），若有效来源变化则主动通知页面清空缓存。 */
export function syncPageClinicalSourceFromUrl(explicitSource?: string | null): boolean {
  if (activeClinicalSourceMode !== 'legacy_compat') return false
  const candidate = isClinicalSourceId(explicitSource)
    ? explicitSource
    : readUrlClinicalSource()
  if (!candidate || candidate === activeCompatClinicalSource) return false
  activeCompatClinicalSource = candidate
  notifySourceChange()
  return true
}

if (typeof window !== 'undefined') {
  window.addEventListener('popstate', () => {
    syncPageClinicalSourceFromUrl()
  })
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
  clearClinicalDemoWardContext()
  notifySourceChange()
}

const ORDINARY_CLINICAL_API_RE =
  /^\/api\/(?:v1\/)?(?:medical-records|emr|discharge-records|patient-panorama|records|qc\/sichuan)(?:\/|$)/u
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

function isAllMaterialCopyBatchPayload(data: unknown): boolean {
  if (!data || typeof data !== 'object') return false
  const refs = (data as { record_refs?: unknown }).record_refs
  if (!Array.isArray(refs) || refs.length === 0) return false
  return refs.every((ref) => {
    if (!ref || typeof ref !== 'object') return false
    const patientId = String((ref as { patient_id?: unknown }).patient_id ?? '').trim()
    const visitId = String((ref as { visit_id?: unknown }).visit_id ?? '').trim()
    return patientId.startsWith('pdfp_') && visitId.startsWith('pdfv_')
  })
}

/** 普通病历默认固定东华；仅在后端显式开启 legacy_compat 时按页签来源透传；历史任务和已登记材料由后端专用路径解析。 */
export function clinicalSourceForRequest(
  url?: string,
  method = 'GET',
  params?: Record<string, unknown>,
  data?: unknown,
): string | undefined {
  if (!url || typeof window === 'undefined') return undefined
  const demoCtx = getClinicalDemoWardContext()
  if (
    (demoCtx.mode === 'standard' || demoCtx.mode === 'historical') &&
    demoCtx.sourceId &&
    isUrlAllowedForClinicalDemoWard(url, method)
  ) {
    return demoCtx.sourceId
  }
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
      method.toUpperCase() === 'POST' &&
      request.pathname === '/api/v1/qc/sichuan/workspace/batch-jobs' &&
      isAllMaterialCopyBatchPayload(data)
    ) {
      return undefined
    }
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
