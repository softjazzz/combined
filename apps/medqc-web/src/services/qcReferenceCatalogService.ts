import { ApiService, type ApiRequestConfig } from '@/services/apiService'

export type QcReferenceCatalogKey =
  | 'surgery_procedure'
  | 'special_antimicrobial'
  | 'key_antimicrobial'
  | 'invasive_procedure'

export type CatalogOverrideStatus = 'baseline' | 'overridden' | 'custom' | 'disabled'

export interface CatalogSummaryCounts {
  total: number
  active: number
  baseline: number
  overridden: number
  custom: number
  disabled: number
  surgery: number
  operation: number
  level_four_surgery: number
}

export interface QcReferenceCatalogSummary {
  key: QcReferenceCatalogKey
  title: string
  short_title: string
  description: string
  affected_rules: string[]
  policy: string
  baseline_version: string
  revision: number
  version_hash: string
  short_hash: string
  updated_at: string | null
  updated_by_name: string
  change_reason: string
  summary: CatalogSummaryCounts
  override_count: number
}

export interface QcReferenceCatalogOverview {
  institute_id: string
  can_edit: boolean
  can_edit_role: boolean
  is_global_admin: boolean
  available_institutes: string[]
  catalogs: QcReferenceCatalogSummary[]
}

export interface QcReferenceCatalogItem {
  key: string
  code?: string
  name: string
  category?: string
  effective_level?: string
  raw_level?: string
  baseline_source?: string
  aliases?: string[]
  exclude_terms?: string[]
  note?: string
  override_status: CatalogOverrideStatus
  is_baseline: boolean
  active: boolean
}

export interface QcReferenceCatalogItemsPage {
  catalog_key: QcReferenceCatalogKey
  title: string
  description: string
  policy: string
  affected_rules: string[]
  baseline_version: string
  institute_id: string
  revision: number
  version_hash: string
  short_hash: string
  updated_at: string | null
  updated_by_name: string
  change_reason: string
  can_edit: boolean
  is_global_admin: boolean
  summary: CatalogSummaryCounts
  filter_options: {
    categories?: string[]
    levels?: string[]
    sources: Array<{ value: string; label: string }>
  }
  items: QcReferenceCatalogItem[]
  total: number
  page: number
  page_size: number
  total_pages: number
}

export interface QcReferenceCatalogItemsQuery {
  instituteId?: string
  keyword?: string
  category?: string
  effectiveLevel?: string
  source?: string
  page: number
  pageSize: number
}

export interface QcReferenceCatalogUpsertPayload {
  institute_id?: string
  code?: string
  name: string
  category?: string
  effective_level?: string
  aliases?: string[]
  exclude_terms?: string[]
  note?: string
  expected_revision?: number
  change_reason?: string
}

export interface QcReferenceCatalogStatusPayload {
  institute_id?: string
  item_key: string
  action: 'disable' | 'restore' | 'delete_custom'
  expected_revision?: number
  change_reason?: string
}

export interface QcReferenceCatalogMutationResult {
  catalog_key: QcReferenceCatalogKey
  institute_id: string
  revision: number
  version_hash: string
  short_hash: string
  updated_at: string | null
  updated_by_name: string
  change_reason: string
  imported_rows?: number
  added?: number
  updated?: number
  disabled?: number
  cleared_overrides?: number
}

export interface CatalogApiParsedError {
  status?: number
  code?: string
  message: string
  currentRevision?: number
  errors: Array<{ row?: number; message: string }>
}

function unwrapEnvelope<T>(payload: unknown): T {
  const envelope =
    payload && typeof payload === 'object' ? (payload as Record<string, unknown>) : {}
  const data = envelope.data && typeof envelope.data === 'object' ? envelope.data : envelope
  return data as unknown as T
}

export function parseCatalogApiError(error: unknown, fallback = '操作失败，请稍后重试'): CatalogApiParsedError {
  const candidate = error as {
    message?: string
    response?: {
      status?: number
      data?: {
        error?: unknown
        detail?: unknown
        message?: string
      }
    }
  }
  const status = candidate?.response?.status
  const rawBody = candidate?.response?.data
  const detail = rawBody?.error ?? rawBody?.detail ?? rawBody?.message

  if (detail && typeof detail === 'object') {
    const obj = detail as Record<string, unknown>
    const rawErrors = Array.isArray(obj.errors) ? obj.errors : []
    return {
      status,
      code: typeof obj.code === 'string' ? obj.code : undefined,
      message: typeof obj.message === 'string' && obj.message.trim() ? obj.message : fallback,
      currentRevision:
        typeof obj.current_revision === 'number' ? obj.current_revision : undefined,
      errors: rawErrors
        .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
        .map((item) => ({
          row: typeof item.row === 'number' ? item.row : undefined,
          message: String(item.message || ''),
        })),
    }
  }

  if (typeof detail === 'string' && detail.trim()) {
    return { status, message: detail.trim(), errors: [] }
  }

  return {
    status,
    message: candidate?.message || fallback,
    errors: [],
  }
}

export async function fetchReferenceCatalogSummaries(
  instituteId?: string,
  config?: ApiRequestConfig,
): Promise<QcReferenceCatalogOverview> {
  const response = await ApiService.getRaw(
    '/api/v1/qc/reference-catalogs',
    {
      institute_id: instituteId?.trim() || undefined,
    },
    config,
  )
  return unwrapEnvelope<QcReferenceCatalogOverview>(response.data)
}

export async function fetchReferenceCatalogItems(
  catalogKey: QcReferenceCatalogKey,
  query: QcReferenceCatalogItemsQuery,
  config?: ApiRequestConfig,
): Promise<QcReferenceCatalogItemsPage> {
  const response = await ApiService.getRaw(
    `/api/v1/qc/reference-catalogs/${encodeURIComponent(catalogKey)}/items`,
    {
      institute_id: query.instituteId?.trim() || undefined,
      keyword: query.keyword?.trim() || undefined,
      category: query.category || undefined,
      effective_level: query.effectiveLevel || undefined,
      source: query.source || undefined,
      page: query.page,
      page_size: query.pageSize,
    },
    config,
  )
  return unwrapEnvelope<QcReferenceCatalogItemsPage>(response.data)
}

export async function upsertReferenceCatalogItem(
  catalogKey: QcReferenceCatalogKey,
  payload: QcReferenceCatalogUpsertPayload,
  config?: ApiRequestConfig,
): Promise<QcReferenceCatalogMutationResult> {
  const response = await ApiService.putRaw(
    `/api/v1/qc/reference-catalogs/${encodeURIComponent(catalogKey)}/items`,
    payload,
    { skipErrorToast: true, ...config },
  )
  return unwrapEnvelope<QcReferenceCatalogMutationResult>(response.data)
}

export async function updateReferenceCatalogItemStatus(
  catalogKey: QcReferenceCatalogKey,
  payload: QcReferenceCatalogStatusPayload,
  config?: ApiRequestConfig,
): Promise<QcReferenceCatalogMutationResult> {
  const response = await ApiService.postRaw(
    `/api/v1/qc/reference-catalogs/${encodeURIComponent(catalogKey)}/items/status`,
    payload,
    { skipErrorToast: true, ...config },
  )
  return unwrapEnvelope<QcReferenceCatalogMutationResult>(response.data)
}

export async function importReferenceCatalogCsv(
  catalogKey: QcReferenceCatalogKey,
  params: {
    file: File
    mode: 'merge' | 'replace_overrides'
    instituteId?: string
    expectedRevision?: number
    changeReason?: string
  },
  config?: ApiRequestConfig,
): Promise<QcReferenceCatalogMutationResult> {
  const form = new FormData()
  form.append('file', params.file)
  form.append('mode', params.mode)
  if (params.instituteId?.trim()) {
    form.append('institute_id', params.instituteId.trim())
  }
  if (typeof params.expectedRevision === 'number') {
    form.append('expected_revision', String(params.expectedRevision))
  }
  if (params.changeReason?.trim()) {
    form.append('change_reason', params.changeReason.trim())
  }
  const response = await ApiService.postRaw(
    `/api/v1/qc/reference-catalogs/${encodeURIComponent(catalogKey)}/import`,
    form,
    {
      skipErrorToast: true,
      headers: { 'Content-Type': 'multipart/form-data' },
      ...config,
    },
  )
  return unwrapEnvelope<QcReferenceCatalogMutationResult>(response.data)
}

export async function resetReferenceCatalog(
  catalogKey: QcReferenceCatalogKey,
  payload: {
    institute_id?: string
    expected_revision?: number
    change_reason?: string
  },
  config?: ApiRequestConfig,
): Promise<QcReferenceCatalogMutationResult> {
  const response = await ApiService.postRaw(
    `/api/v1/qc/reference-catalogs/${encodeURIComponent(catalogKey)}/reset`,
    payload,
    { skipErrorToast: true, ...config },
  )
  return unwrapEnvelope<QcReferenceCatalogMutationResult>(response.data)
}

export async function downloadReferenceCatalogTemplate(
  catalogKey: QcReferenceCatalogKey,
  instituteId?: string,
): Promise<{ blob: Blob; filename: string }> {
  const response = await ApiService.getRaw<Blob>(
    `/api/v1/qc/reference-catalogs/${encodeURIComponent(catalogKey)}/template`,
    {
      institute_id: instituteId?.trim() || undefined,
    },
    {
      responseType: 'blob',
      skipErrorToast: true,
    },
  )
  const disposition = String(response.headers?.['content-disposition'] || '')
  const matched = disposition.match(/filename="?([^";]+)"?/i)
  const filename = matched?.[1] || `${catalogKey}_import_template.csv`
  return {
    blob: response.data instanceof Blob ? response.data : new Blob([response.data as BlobPart]),
    filename,
  }
}
