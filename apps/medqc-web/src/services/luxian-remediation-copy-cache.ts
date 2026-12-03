import type {
  Luxian0609RemediationCopyPayload,
  Luxian0609RemediationCopyRequest,
  RemediationCopyServiceResult,
} from './luxian-remediation-copy-service'

export const REMEDIATION_COPY_CACHE_MAX_ENTRIES = 200
export const REMEDIATION_COPY_CACHE_TTL_MS = 120_000

interface CachedRemediationCopyEntry {
  expiresAt: number
  result: RemediationCopyServiceResult<Luxian0609RemediationCopyPayload>
}

const remediationCopyCache = new Map<string, CachedRemediationCopyEntry>()
const inFlightRemediationCopyRequests = new Map<
  string,
  Promise<RemediationCopyServiceResult<Luxian0609RemediationCopyPayload>>
>()
let remediationCopyCacheGeneration = 0

export function clearLuxian0609RemediationCopyCache(): void {
  remediationCopyCacheGeneration += 1
  remediationCopyCache.clear()
  inFlightRemediationCopyRequests.clear()
}

export function getRemediationCopyCacheGeneration(): number {
  return remediationCopyCacheGeneration
}

export function buildRemediationCopyCacheKey(
  payload: Luxian0609RemediationCopyRequest,
  cacheScopeKey = '',
): string {
  return JSON.stringify([
    String(cacheScopeKey || ''),
    String(payload.rule_id || '')
      .trim()
      .toUpperCase(),
    String(payload.institute_id || '').trim(),
    String(payload.patient_id || '').trim(),
    String(payload.visit_id || '').trim(),
    String(payload.job_id || '').trim(),
    String(payload.record_ref || '').trim(),
    String(payload.result_view || 'latest')
      .trim()
      .toLowerCase(),
  ])
}

export function getCachedRemediationCopyResult(
  key: string,
  now = Date.now(),
): RemediationCopyServiceResult<Luxian0609RemediationCopyPayload> | null {
  const cached = remediationCopyCache.get(key)
  if (!cached) return null
  if (now < cached.expiresAt) {
    remediationCopyCache.delete(key)
    remediationCopyCache.set(key, cached)
    return cached.result
  }
  remediationCopyCache.delete(key)
  return null
}

export function setCachedRemediationCopyResult(
  key: string,
  result: RemediationCopyServiceResult<Luxian0609RemediationCopyPayload>,
  generation: number,
): void {
  if (generation !== remediationCopyCacheGeneration) return
  remediationCopyCache.delete(key)
  remediationCopyCache.set(key, {
    expiresAt: Date.now() + REMEDIATION_COPY_CACHE_TTL_MS,
    result,
  })
  while (remediationCopyCache.size > REMEDIATION_COPY_CACHE_MAX_ENTRIES) {
    const oldestKey = remediationCopyCache.keys().next().value
    if (oldestKey === undefined) break
    remediationCopyCache.delete(oldestKey)
  }
}

export function getInFlightRemediationCopyRequest(
  key: string,
): Promise<RemediationCopyServiceResult<Luxian0609RemediationCopyPayload>> | undefined {
  return inFlightRemediationCopyRequests.get(key)
}

export function setInFlightRemediationCopyRequest(
  key: string,
  task: Promise<RemediationCopyServiceResult<Luxian0609RemediationCopyPayload>>,
): void {
  inFlightRemediationCopyRequests.set(key, task)
  task.finally(() => {
    if (inFlightRemediationCopyRequests.get(key) === task) {
      inFlightRemediationCopyRequests.delete(key)
    }
  })
}
