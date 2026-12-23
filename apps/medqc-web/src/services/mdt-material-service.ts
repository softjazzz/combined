import axios, { AxiosHeaders, type AxiosResponse } from 'axios'
import { LONG_REQUEST_TIMEOUT_MS, STANDARD_REQUEST_TIMEOUT_MS } from '@/config/requestTimeouts'
import { apiClient, type ApiRequestConfig } from '@/services/apiService'
import type { LabTrendsResult } from '@/services/discharge-records'
import type { PanoramaCaseRef } from '@/services/patient-panorama-service'
import { normalizeApiSuccess } from '@/utils/api-envelope'
import { MDT_PATH, MDT_PREPARE_PATH } from '@/utils/clinical-source'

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

interface HistoryOnly {
  history_only: true
  generation_enabled: false
  review_enabled: boolean
}

export type MdtCoverageStatus =
  | 'available'
  | 'empty_confirmed'
  | 'pending_report'
  | 'unknown_coverage'
  | 'not_integrated'
  | 'query_failed'
  | 'unauthorized'

export interface MdtSourceCoverageItem {
  source_key: string
  label: string
  status: MdtCoverageStatus
  status_label: string
  count: number
  latest_time?: string | null
  basis?: string
}

export interface PreparedCase {
  history_only?: false
  generation_enabled?: boolean
  source_token?: string
  nominations?: { rules?: Nomination[]; anomalies?: Nomination[] }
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
  source_coverage?: MdtSourceCoverageItem[]
  lab_trends?: LabTrendsResult | null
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

interface Nomination {
  id: string
  text: string
}

interface DiscussionPoint {
  text: string
  origin: 'doctor' | 'ai' | 'consultation'
  ai_original?: string
}

export interface MdtInputs extends PanoramaCaseRef {
  mode: MdtMode
  cutoff_time: string
  anchor: Anchor | null
  source_content_hash: string
  source_token: string
  discussion_points: DiscussionPoint[]
  departments: string[]
  length: 'standard' | 'brief'
  scene: 'internal' | 'external' | 'remote'
  expected_material_id?: string
  expected_revision?: number
}

export interface MdtSuggestion {
  text: string
  reason?: string
  fact_ids: string[]
  sources: string[]
}

export interface MdtSuggestions {
  additions: MdtSuggestion[]
  refinements: Array<MdtSuggestion & { index: number }>
  departments: MdtSuggestion[]
}

export interface MdtJobRef {
  job_id: string
  material_id: string
}

export interface MdtJob extends MdtJobRef {
  status: 'queued' | 'running' | 'failed' | 'succeeded'
  stage: string | null
  percent: number
  completed_batches?: number
  total_batches?: number
  error_code?: string | null
}

export interface MdtVersion extends MdtJobRef {
  version: number
  status: 'generating' | 'failed' | MdtDraft['status']
  review_enabled?: boolean
  pending_director?: boolean
  cutoff_time: string
  mode: MdtMode
  created_at: string
}

export type MdtProvenance = 'structured' | 'excerpt' | 'ai_summary' | 'doctor'

export interface MdtBlock {
  source?: string
  alert?: string
  rule?: string
  acknowledged?: boolean
  fact_ids: string[]
  block_id: string
  text: string
  inferred: boolean
  provenance?: MdtProvenance
  edited_by_doctor?: boolean
  // 历史已保存材料兼容字段，不再用于界面红黄灯或逐句审核阻断。
  verification_issues?: string[]
  verification_status?: string
  verification_notes?: string[]
}

export interface MdtPatientInfo {
  department: string
  discharge_department?: string
  sex?: string
  age?: string
  admission_time?: string
  discharge_time?: string
  cutoff_time?: string
  hospital_days?: number | null
  mode?: string
}

export interface MdtRawDiagnosis {
  diagnosis_name: string
  diagnosis_type: string
  diagnosis_source: string
  diagnosis_code?: string
  is_main?: boolean
  diagnosis_time?: string
  document_id?: string
  source_table?: string
}

export interface MdtRawConsultation {
  document_id: string
  department: string
  time: string
  status: 'official_opinion' | 'request_only' | 'unstructured_record'
  has_official_opinion: boolean
  opinion: string
  excerpt: string
  fact_ids: string[]
  doc_ref?: string
  truncated?: boolean
}

export interface MdtRawSurgery {
  document_id: string
  title: string
  time: string
  excerpt: string
  doc_ref?: string
  fact_ids?: string[]
  truncated?: boolean
}

export interface MdtStoppedOrder {
  fact_id: string
  drug_name: string
  prescribed_datetime: string
  stopped_at: string
}

export interface DraftContent {
  schema_version?: string
  patient_info?: MdtPatientInfo
  title: MdtBlock
  discussion_points: DiscussionPoint[]
  departments: string[]
  summary: MdtBlock[]
  course: MdtBlock[]
  key_findings: MdtBlock[]
  raw_diagnoses?: MdtRawDiagnosis[]
  labs: Array<{
    fact_id: string
    item_name: string
    item_code: string
    specimen?: string
    specimen_status?: string
    labtest_subject?: string
    report_time: string
    value: string
    unit: string
    abnormal_indicator: string
    reference_range: string
  }>
  exams: Array<{
    fact_id: string
    exam_name: string
    source_table?: string
    report_time: string
    conclusion: string
  }>
  data_alerts: Array<MdtBlock & { is_error: boolean }>
  diagnoses: MdtBlock[]
  treatment: MdtBlock[]
  orders: Array<{
    fact_id: string
    prescribed_datetime: string
    drug_name: string
    dose: string
    unit: string
    frequency: string
    route: string
  }>
  stopped_orders?: MdtStoppedOrder[]
  surgeries?: MdtRawSurgery[]
  raw_consultations?: MdtRawConsultation[]
  prior_consults: MdtBlock[]
  issues: Array<{
    point_index: number
    conflict: MdtBlock
    evidence: MdtBlock[]
    ask_departments: string[]
  }>
  extra_hints: MdtBlock[]
  rule_hints: Array<MdtBlock & { applicable: boolean }>
  dept_focus: Array<{ dept: string; empty_reason?: string; items: Array<MdtBlock & { check: string }> }>
  mdt_opinion?: MdtBlock
  source_availability?: Record<string, 'available' | 'empty' | 'missing'>
  missing_tables?: string[]
  gaps: PreparedCase['gaps']
  warnings: string[]
}

export type MdtBlockAction =
  | { action: 'edit'; text: string }
  | { action: 'delete' }

export interface MdtEvidence {
  fact_id: string
  source: string
  time: string
  quote: string
  before: string
  after: string
  available: boolean
  source_key?: string
  document_id?: string
  record_id?: string
}

export interface MdtComparison {
  source: string
  time: string
  text: string
}

export interface MdtDraft
  extends Pick<MdtInputs, 'mode' | 'scene' | 'length' | 'cutoff_time' | 'anchor'> {
  material_id: string
  version: number
  revision: number
  status: 'draft' | 'reviewed' | 'archived'
  review_enabled: boolean
  history_only?: boolean
  rule_details?: Array<{
    rule_id: string
    name: string
    excluded_reason: string
    timeline: Array<{ drug: string; status: string; last_seen: string }>
  }>
  require_director_review?: boolean
  pending_director: boolean
  first_signed_at: string | null
  reviewed_at: string | null
  review_declaration?: string
  permissions: {
    can_edit: boolean
    can_review: boolean
    can_evidence?: boolean
    can_archive: boolean
    can_compare: boolean
    can_regenerate: boolean
    can_export?: boolean
  }
  blockers: string[]
  block_actions: Record<string, { can_delete: boolean; confirmable_issues?: string[] }>
  source_outdated: boolean
  content_json: DraftContent
  lab_trends?: LabTrendsResult | null
  source_coverage?: MdtSourceCoverageItem[]
  stats_json: {
    pending_count?: number
    unread_alerts?: number
    edited_count?: number
    total_blocks: number
    intensive_docs: number
    light_docs: number
    reference_count: number
  }
}

export class MdtPrepareError extends Error {
  constructor(
    message: string,
    readonly status?: number,
    readonly outdated = false,
    readonly code?: string,
  ) {
    super(message)
  }
}

function requireCase(input: PanoramaCaseRef) {
  if (![input.institute_id, input.patient_id, input.visit_id].every((v) => v?.trim())) {
    throw new MdtPrepareError('病例信息不完整，请重新进入病历。', 422)
  }
}

async function request<T>(
  url: string,
  input: PrepareRequest & { fact_ids?: string; before_version?: number },
  body?:
    | (MdtInputs & { confirmed?: boolean })
    | { revision: number; action?: string; text?: string },
  method: 'patch' | 'post' = 'post',
): Promise<T> {
  requireCase(input)
  const config: ApiRequestConfig = {
    params: input,
    timeout: body && 'source_token' in body ? LONG_REQUEST_TIMEOUT_MS : STANDARD_REQUEST_TIMEOUT_MS,
    skipErrorToast: true,
  }
  try {
    const response = body
      ? await apiClient[method](url, body, config)
      : await apiClient.get(url, config)
    const result = normalizeApiSuccess<T>(response.data)
    if (result.success && result.data) return result.data
  } catch (error) {
    const status = axios.isAxiosError(error) ? error.response?.status : undefined
    const reason = axios.isAxiosError(error) ? error.response?.data : null
    const detail = [reason?.detail, reason?.error].find((v) => typeof v === 'string')
    if (status === 422 && detail === 'mdt_directive') {
      throw new MdtPrepareError('请将讨论点中的治疗指令改为中性问题，并核对拟请科室。', status, false, detail)
    }
    if (status === 409 && detail === 'mdt_source_outdated') {
      throw new MdtPrepareError('取材已变化，请核对更新后的资料。', status, true, detail)
    }
    if (status === 409 && detail === 'mdt_revision_conflict') {
      throw new MdtPrepareError('版本冲突，材料已更新，请重新加载后再操作。', status, false, detail)
    }
    const notFoundCode =
      status === 404
        ? detail === '未找到对应句子' || detail === '未找到对应异常'
          ? 'mdt_item_missing'
          : detail === '未找到材料' || detail === '未开放审核'
            ? 'mdt_material_unavailable'
            : undefined
        : undefined
    const messages: Record<number, string> = {
      401: '请重新登录后再查看。',
      403: '无权访问此材料。',
      404: '当前环境未开放 MDT 材料准备，或病例不存在。',
      409:
        body && 'revision' in body
          ? '版本冲突，请重新加载后再操作。'
          : '临床来源已变更，请重新进入病历。',
      422: body
        ? '请核对讨论点、拟请科室和所选范围。'
        : '病例时间或会诊时点无效，请核对住院时间和所选范围。',
    }
    throw new MdtPrepareError((status && messages[status]) || '请求失败，请稍后重试。', status, false, notFoundCode)
  }
  throw new MdtPrepareError('未取得有效结果，请重试。')
}

export async function prepareMdt(input: PrepareRequest) {
  const result = await request<PreparedCase | HistoryOnly>(MDT_PREPARE_PATH, input)
  if (result.history_only === true) return result
  if (result.source_content_hash && result.selected?.cutoff_time) return result
  throw new MdtPrepareError('未取得有效的取材范围，请重新加载。')
}

function identity({ institute_id, patient_id, visit_id }: PanoramaCaseRef) {
  return { institute_id, patient_id, visit_id }
}

export function suggestMdt(input: MdtInputs) {
  return request<MdtSuggestions>(MDT_PATH + '/suggestions', identity(input), input)
}

export function submitMdt(input: MdtInputs & { confirmed: true }) {
  return request<MdtJobRef>(MDT_PATH, identity(input), input)
}

export function listMdtVersions(caseRef: PanoramaCaseRef, beforeVersion?: number) {
  return request<{
    materials: MdtVersion[]
    review_enabled?: boolean
    history_only?: boolean
    next_before_version?: number | null
  }>(MDT_PATH, {
    ...identity(caseRef),
    ...(beforeVersion === undefined ? {} : { before_version: beforeVersion }),
  })
}

export function getMdtJob(caseRef: PanoramaCaseRef, id: string) {
  return request<MdtJob>(MDT_PATH + '/jobs/' + encodeURIComponent(id), identity(caseRef))
}

export function getMdtDraft(caseRef: PanoramaCaseRef, id: string) {
  return request<MdtDraft>(materialPath(id), identity(caseRef))
}

function materialPath(id: string) {
  return MDT_PATH + '/' + encodeURIComponent(id)
}

const MDT_EVIDENCE_MAX_BATCH_IDS = 64
const MDT_EVIDENCE_MAX_QUERY_CHARS = 1024

function splitEvidenceBatches(factIds: string[]): string[][] {
  const uniqueIds = Array.from(new Set(factIds.map((id) => String(id ?? '').trim()).filter(Boolean)))
  if (uniqueIds.length === 0) return []
  const batches: string[][] = []
  let current: string[] = []
  let currentLen = 0
  for (const id of uniqueIds) {
    const extra = current.length === 0 ? id.length : id.length + 1
    if (
      current.length > 0 &&
      (current.length >= MDT_EVIDENCE_MAX_BATCH_IDS || currentLen + extra > MDT_EVIDENCE_MAX_QUERY_CHARS)
    ) {
      batches.push(current)
      current = [id]
      currentLen = id.length
    } else {
      current.push(id)
      currentLen += extra
    }
  }
  if (current.length > 0) batches.push(current)
  return batches
}

export interface MdtEvidenceResponse {
  items: MdtEvidence[]
  incomplete?: boolean
  requestedCount?: number
  missingCount?: number
  missingIds?: string[]
}

export async function getMdtEvidence(
  caseRef: PanoramaCaseRef,
  id: string,
  factIds: string[],
): Promise<MdtEvidenceResponse> {
  const batches = splitEvidenceBatches(factIds)
  const uniqueIds = batches.flat()
  if (uniqueIds.length === 0) {
    return { items: [], incomplete: false, requestedCount: 0, missingCount: 0, missingIds: [] }
  }
  const items: MdtEvidence[] = []
  let missingBatchPayload = false
  for (const batch of batches) {
    const part = await request<{ items?: MdtEvidence[] }>(materialPath(id) + '/evidence', {
      ...identity(caseRef),
      fact_ids: batch.join(','),
    })
    if (Array.isArray(part?.items)) {
      items.push(...part.items)
    } else {
      missingBatchPayload = true
    }
  }
  const returnedIds = new Set(
    items.map((item) => String(item?.fact_id ?? '').trim()).filter(Boolean),
  )
  const missingIds = uniqueIds.filter((fid) => !returnedIds.has(fid))
  const incomplete = missingBatchPayload || missingIds.length > 0
  return {
    items,
    incomplete,
    requestedCount: uniqueIds.length,
    missingCount: missingIds.length,
    missingIds,
  }
}

export function getMdtComparison(caseRef: PanoramaCaseRef, id: string) {
  return request<MdtComparison>(materialPath(id) + '/replay-comparison', identity(caseRef))
}

export function patchMdtBlock(
  caseRef: PanoramaCaseRef,
  id: string,
  revision: number,
  blockId: string,
  action: MdtBlockAction,
) {
  return request<MdtDraft>(
    materialPath(id) + '/blocks/' + encodeURIComponent(blockId),
    identity(caseRef),
    { revision, ...action },
    'patch',
  )
}

export function reviewMdt(caseRef: PanoramaCaseRef, id: string, revision: number) {
  return request<MdtDraft>(materialPath(id) + '/review', identity(caseRef), { revision })
}

export function archiveMdt(caseRef: PanoramaCaseRef, id: string, revision: number) {
  return request<MdtDraft>(materialPath(id) + '/archive', identity(caseRef), { revision })
}

const exportMime = {
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  pdf: 'application/pdf',
  text: 'text/plain',
  json: 'application/json',
}
export type MdtExportFormat = keyof typeof exportMime

function readExport(
  { status, data, headers }: AxiosResponse<ArrayBuffer>,
  format: MdtExportFormat,
) {
  const header =
    headers instanceof AxiosHeaders
      ? headers.get('content-type')
      : (headers['content-type'] ?? headers['Content-Type'])
  if (
    status !== 200 ||
    !(data instanceof ArrayBuffer) ||
    !data.byteLength ||
    typeof header !== 'string'
  )
    return
  const contentType = header.toLowerCase().trim()
  const mime = contentType.split(';')[0].trim()
  if (mime !== exportMime[format]) return

  if (format === 'text') {
    if (!/^text\/plain(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?$/u.test(contentType)) return
    const text = new TextDecoder('utf-8', { fatal: true }).decode(data)
    if (/^\s*(?:<|\{|\[)/u.test(text) || !text.includes('仅限本次会诊讨论')) return
    return text
  }
  if (format === 'json') {
    if (!/^application\/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?$/u.test(contentType)) return
    const raw = new TextDecoder('utf-8', { fatal: true }).decode(data)
    try {
      const parsed = JSON.parse(raw) as Record<string, unknown>
      if (!parsed || typeof parsed !== 'object' || parsed.non_electronic_signature !== true) return
    } catch {
      return
    }
    return new Blob([data], { type: 'application/json; charset=utf-8' })
  }
  const magic = format === 'pdf' ? '%PDF-' : 'PK\x03\x04'
  if (data.byteLength <= magic.length) return
  const prefix = new Uint8Array(data, 0, magic.length)
  if (String.fromCharCode(...prefix) !== magic) return
  return new Blob([data], { type: mime })
}

export async function exportMdt(
  caseRef: PanoramaCaseRef,
  id: string,
  revision: number,
  format: MdtExportFormat,
  withAiAppendix = false,
): Promise<Blob | string> {
  requireCase(caseRef)
  if (!/^[\w-]+$/u.test(id) || !Number.isSafeInteger(revision) || revision < 1) {
    throw new MdtPrepareError('材料版本无效，请重新加载后再操作。', 422)
  }
  const config: ApiRequestConfig = {
    params: { ...identity(caseRef), revision, format, with_ai_appendix: withAiAppendix },
    headers: { Accept: exportMime[format] },
    responseType: 'arraybuffer',
    timeout: LONG_REQUEST_TIMEOUT_MS,
    skipErrorToast: true,
  }
  try {
    const response = await apiClient.get<ArrayBuffer>(materialPath(id) + '/export', config)
    const result = readExport(response, format)
    if (result) return result
  } catch (error) {
    const status = axios.isAxiosError(error) ? error.response?.status : undefined
    const messages: Record<number, string> = {
      401: '请重新登录后再导出。',
      403: '无权访问此材料。',
      409: '版本冲突，请重新加载后再操作。',
    }
    throw new MdtPrepareError((status && messages[status]) || '导出失败，请稍后重试。', status)
  }
  throw new MdtPrepareError('未取得有效导出内容，请重试。')
}

export interface MdtExportJsonSection {
  section_index?: number
  heading: string
  paragraphs: string[]
  tables: Array<{ caption: string; headers: string[]; rows: string[][] }>
}

export interface MdtExportJsonPayload {
  title: string
  scope: string
  declaration: string
  watermark: string
  non_electronic_signature: true
  export_scope?: {
    default_excluded_fields?: string[]
    included_clinical_notices?: string[]
  }
  sections: MdtExportJsonSection[]
}

export async function parseMdtExportJsonResult(result: Blob | string): Promise<MdtExportJsonPayload> {
  let rawText = ''
  if (typeof result === 'string') {
    rawText = result
  } else if (result instanceof Blob) {
    if (typeof result.text === 'function') {
      rawText = await result.text()
    } else if (typeof FileReader !== 'undefined') {
      rawText = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader()
        reader.onload = () => resolve(typeof reader.result === 'string' ? reader.result : '')
        reader.onerror = () => reject(reader.error || new Error('blob read failed'))
        reader.readAsText(result, 'utf-8')
      })
    } else {
      rawText = await new Response(result).text()
    }
  }
  if (!rawText.trim()) {
    throw new MdtPrepareError('未取得有效导出内容，请重试。')
  }
  let parsed: MdtExportJsonPayload
  try {
    parsed = JSON.parse(rawText) as MdtExportJsonPayload
  } catch {
    throw new MdtPrepareError('导出内容格式无效，请重试。')
  }
  if (
    !parsed ||
    typeof parsed !== 'object' ||
    parsed.non_electronic_signature !== true ||
    !Array.isArray(parsed.sections)
  ) {
    throw new MdtPrepareError('未取得有效导出内容，请重试。')
  }
  return parsed
}
