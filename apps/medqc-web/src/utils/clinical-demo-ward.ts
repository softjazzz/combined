import { readonly, ref } from 'vue'

export type ClinicalDemoMode = 'official' | 'standard' | 'historical'
export type ClinicalDemoSourceId = 'demo_standard' | 'demo_historical'

export interface ActiveClinicalDemoWardContext {
  mode: ClinicalDemoMode
  sourceId: ClinicalDemoSourceId | null
  stateSourceId: string | null
  wardId: string
  demoClock: string
}

const DEFAULT_CONTEXT: ActiveClinicalDemoWardContext = {
  mode: 'official',
  sourceId: null,
  stateSourceId: null,
  wardId: '',
  demoClock: '',
}

const activeDemoContext = ref<ActiveClinicalDemoWardContext>({ ...DEFAULT_CONTEXT })
const demoChangeListeners = new Set<() => void>()

// 仅允许 AI 临床文书相关只读/草稿接口携带演示来源头；严禁透传至任何质控、评分、统计或医院报表接口
const ALLOWED_DEMO_PREFIX_RE =
  /^\/api\/v1\/(?:ward-assistant|patient-panorama|discharge-records|mdt-materials|emr)(?:\/|\?|$)/u
const ALLOWED_DEMO_GET_RE =
  /^\/api\/medical-records\/(?:workstation|list|departments)(?:\?|$)/u

export function isUrlAllowedForClinicalDemoWard(url?: string, method = 'GET'): boolean {
  if (!url) return false
  const cleanPath = url.split('?')[0]
  if (ALLOWED_DEMO_PREFIX_RE.test(cleanPath)) return true
  if (method.toUpperCase() === 'GET' && ALLOWED_DEMO_GET_RE.test(cleanPath)) return true
  return false
}

export function onClinicalDemoWardChange(listener: () => void): () => void {
  demoChangeListeners.add(listener)
  return () => {
    demoChangeListeners.delete(listener)
  }
}

function notifyDemoWardChange() {
  demoChangeListeners.forEach((listener) => listener())
}

export function useActiveClinicalDemoWardContext() {
  return readonly(activeDemoContext)
}

export function getClinicalDemoWardContext(): ActiveClinicalDemoWardContext {
  return activeDemoContext.value
}

export function isClinicalDemoWardActive(): boolean {
  const ctx = activeDemoContext.value
  return (ctx.mode === 'standard' || ctx.mode === 'historical') && Boolean(ctx.sourceId)
}

export function getClinicalDemoSourceFingerprint(): string {
  const ctx = activeDemoContext.value
  if ((ctx.mode !== 'standard' && ctx.mode !== 'historical') || !ctx.sourceId) {
    return ''
  }
  return `${ctx.stateSourceId || ctx.sourceId}@${ctx.demoClock}`
}

export function getClinicalDemoWardHeadersForRequest(
  url?: string,
  method = 'GET',
): Record<string, string> | null {
  const ctx = activeDemoContext.value
  if ((ctx.mode !== 'standard' && ctx.mode !== 'historical') || !ctx.sourceId) {
    return null
  }
  if (!isUrlAllowedForClinicalDemoWard(url, method)) {
    return null
  }
  const headers: Record<string, string> = {
    'X-Clinical-Source': ctx.sourceId,
  }
  if (ctx.wardId) headers['X-Demo-Ward-Id'] = ctx.wardId
  if (ctx.demoClock) headers['X-Demo-Clock'] = ctx.demoClock
  return headers
}

export function applyClinicalDemoWardContext(
  next: Partial<ActiveClinicalDemoWardContext>,
): boolean {
  const mode: ClinicalDemoMode =
    next.mode === 'standard' || next.mode === 'historical' ? next.mode : 'official'
  const sourceId: ClinicalDemoSourceId | null =
    mode === 'standard'
      ? 'demo_standard'
      : mode === 'historical'
        ? 'demo_historical'
        : null
  const wardId = mode === 'official' ? '' : String(next.wardId || '').trim()
  const demoClock = mode === 'official' ? '' : String(next.demoClock || '').trim()
  const stateSourceId =
    mode === 'official'
      ? null
      : String(next.stateSourceId || (wardId ? `demo:${mode}:${wardId}` : '')).trim() || null

  const prev = activeDemoContext.value
  const changed =
    prev.mode !== mode ||
    prev.sourceId !== sourceId ||
    prev.stateSourceId !== stateSourceId ||
    prev.wardId !== wardId ||
    prev.demoClock !== demoClock

  activeDemoContext.value = { mode, sourceId, stateSourceId, wardId, demoClock }
  if (changed) {
    notifyDemoWardChange()
  }
  return changed
}

export function clearClinicalDemoWardContext(): boolean {
  return applyClinicalDemoWardContext(DEFAULT_CONTEXT)
}
