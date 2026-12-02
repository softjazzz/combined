import type {
  EditableMedicalRecordDocument,
  ManualSamplePoolItem,
  ManualSamplePoolRecord,
  TestRecordDiffOp,
  TestRecordDiffPatch,
  TestRecordDiffReceiptEntry,
} from './types'
import type { CopyDiffReceiptEntry } from './copyQcDiff'
import { testRecordDocumentTypeOptions } from './syntheticCaseBuilder'
import { formatPlannedOrderEndTime } from './medicalOrderDisplay'
import { formatDocSortTime } from '../utils/documentDisplay'

const BEIJING_OFFSET = '+08:00'

function isValidCalendarDateParts(
  year: number,
  month: number,
  day: number,
  hour: number,
  minute: number,
  second: number,
): boolean {
  if (
    month < 1 ||
    month > 12 ||
    day < 1 ||
    day > 31 ||
    hour < 0 ||
    hour > 23 ||
    minute < 0 ||
    minute > 59 ||
    second < 0 ||
    second > 59
  ) {
    return false
  }
  const utcCheck = new Date(Date.UTC(year, month - 1, day, hour, minute, second))
  return (
    utcCheck.getUTCFullYear() === year &&
    utcCheck.getUTCMonth() === month - 1 &&
    utcCheck.getUTCDate() === day &&
    utcCheck.getUTCHours() === hour &&
    utcCheck.getUTCMinutes() === minute &&
    utcCheck.getUTCSeconds() === second
  )
}

export function formatDateInBeijingIso(date: Date): string {
  const parts = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(date)
  const get = (type: Intl.DateTimeFormatPartTypes) =>
    parts.find((part) => part.type === type)?.value || ''
  return `${get('year')}-${get('month')}-${get('day')}T${get('hour')}:${get('minute')}:${get('second')}${BEIJING_OFFSET}`
}

export function isEditableCopyBlankDateTime(value?: string): boolean {
  const text = String(value || '').trim()
  return !text || text === '-' || text === '未返回'
}

export function normalizeEditableCopyDateTime(value?: string): string | undefined {
  const text = String(value || '').trim()
  if (!text || text === '-' || text === '未返回') return undefined
  const normalized = text.includes('T') ? text : text.replace(' ', 'T')
  const tzMatch = normalized.match(
    /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?(Z|[+-]\d{2}:?\d{2})?$/iu,
  )
  if (tzMatch) {
    const year = Number(tzMatch[1])
    const month = Number(tzMatch[2])
    const day = Number(tzMatch[3])
    const hour = Number(tzMatch[4])
    const minute = Number(tzMatch[5])
    const second = tzMatch[6] ? Number(tzMatch[6]) : 0
    const msRaw = tzMatch[7] || ''
    const offsetRaw = tzMatch[8] || ''
    if (!isValidCalendarDateParts(year, month, day, hour, minute, second)) {
      return undefined
    }
    const pad = (input: number) => String(input).padStart(2, '0')
    const msSuffix = msRaw ? `.${msRaw.slice(0, 3)}` : ''
    if (!offsetRaw) {
      return `${tzMatch[1]}-${pad(month)}-${pad(day)}T${pad(hour)}:${pad(minute)}:${pad(second)}${msSuffix}${BEIJING_OFFSET}`
    }
    const normalizedOffset =
      offsetRaw.toUpperCase() === 'Z'
        ? 'Z'
        : offsetRaw.includes(':')
          ? offsetRaw
          : `${offsetRaw.slice(0, 3)}:${offsetRaw.slice(3)}`
    const candidate = `${tzMatch[1]}-${pad(month)}-${pad(day)}T${pad(hour)}:${pad(minute)}:${pad(second)}${msSuffix}${normalizedOffset}`
    const parsed = new Date(candidate)
    if (Number.isNaN(parsed.getTime())) return undefined
    return normalizedOffset === 'Z' ? formatDateInBeijingIso(parsed) : candidate
  }
  const dateOnlyMatch = normalized.match(/^(\d{4})-(\d{2})-(\d{2})$/u)
  if (dateOnlyMatch) {
    const year = Number(dateOnlyMatch[1])
    const month = Number(dateOnlyMatch[2])
    const day = Number(dateOnlyMatch[3])
    if (!isValidCalendarDateParts(year, month, day, 0, 0, 0)) return undefined
    return `${dateOnlyMatch[1]}-${dateOnlyMatch[2]}-${dateOnlyMatch[3]}T00:00:00${BEIJING_OFFSET}`
  }
  return undefined
}

export const EDITABLE_COPY_DOCUMENT_TYPE_TO_TABLE: Record<string, string> = {
  admission_record: 'admission_record',
  first_course_record: 'first_course_record',
  daily_course_record: 'daily_course_record',
  senior_course_record: 'senior_course_record',
  rescue_record: 'rescue_record',
  consultation_record: 'consultation_record',
  discharge_record: 'discharge_record',
  surgery_record: 'surgery_record',
  presurg_summary: 'presurg_summary',
  presurg_discussion: 'presurg_discussion',
  surgery_safecheck_record: 'surgery_safecheck_record',
  surgery_inform_consent: 'surgery_inform_consent',
  anesthesia_record: 'anesthesia_record',
  exam_report: 'exam_item_report',
  lab_report: 'labtest_item_report',
  medical_order: 'inpat_nondrug_order',
  blood_application: 'blood_application',
  bloodtrans_record: 'bloodtrans_record',
  other: 'daily_course_record',
}

export type PristineEditableDocumentSnapshot = {
  key: string
  table: string
  sourceDocumentId: string
  compositeKey: string
  title: string
  content: string
  recordTime: string
  normalizedRecordTime: string | null
  submitTime?: string
  normalizedSubmitTime?: string | null
}

export type PristineEditableDocumentIndex = {
  snapshots: PristineEditableDocumentSnapshot[]
  initialDocKeys: Set<string>
}

export type EditableCopyDiffSummary = {
  deletedCount: number
  updatedCount: number
  insertedCount: number
  totalChanges: number
  modifiedKeys: Set<string>
}

export type EditableCopyDiffBuildResult = {
  ops: TestRecordDiffOp[]
  summary: EditableCopyDiffSummary
  invalidRecordTimeDoc?: EditableMedicalRecordDocument
  invalidSubmitTimeDoc?: EditableMedicalRecordDocument
}

const VALID_CDM_TABLE_NAME_PATTERN = /^[a-z][a-z0-9_]*$/u

export function resolveEditableDocumentSourceTable(
  document?: Partial<EditableMedicalRecordDocument> | null,
): string {
  const direct = String(document?.source_table || '').trim()
  if (direct) return direct
  const docType = String(document?.document_type || '').trim()
  if (!docType) return ''
  if (docType in EDITABLE_COPY_DOCUMENT_TYPE_TO_TABLE) {
    return EDITABLE_COPY_DOCUMENT_TYPE_TO_TABLE[docType]
  }
  if (VALID_CDM_TABLE_NAME_PATTERN.test(docType)) {
    return docType
  }
  return ''
}

export function resolveEditableDocumentSourceId(
  document?: Partial<EditableMedicalRecordDocument> | null,
): string {
  return String(document?.source_document_id || document?.document_id || '').trim()
}

export function resolveEditableDocumentInsertTable(
  document?: Partial<EditableMedicalRecordDocument> | null,
): string {
  const resolved = resolveEditableDocumentSourceTable(document)
  return resolved || 'daily_course_record'
}

export function buildPristineDocumentCompositeKey(
  table: string,
  sourceDocumentId: string,
): string {
  return `${table}::${sourceDocumentId}`
}

export function buildPristineEditableDocumentIndex(
  documents: EditableMedicalRecordDocument[],
): PristineEditableDocumentIndex {
  const snapshots: PristineEditableDocumentSnapshot[] = []
  const initialDocKeys = new Set<string>()
  const seenCompositeKeys = new Set<string>()

  documents.forEach((document) => {
    if (document.key) initialDocKeys.add(document.key)
    const table = resolveEditableDocumentSourceTable(document)
    const sourceDocumentId = resolveEditableDocumentSourceId(document)
    if (!table || !sourceDocumentId) return
    const compositeKey = buildPristineDocumentCompositeKey(table, sourceDocumentId)
    if (seenCompositeKeys.has(compositeKey)) return
    seenCompositeKeys.add(compositeKey)
    const recordTime = String(document.record_time || '')
    const submitTime = String(document.submit_time || '')
    snapshots.push({
      key: document.key,
      table,
      sourceDocumentId,
      compositeKey,
      title: String(document.title || ''),
      content: String(document.content || ''),
      recordTime,
      normalizedRecordTime: isEditableCopyBlankDateTime(recordTime)
        ? null
        : (normalizeEditableCopyDateTime(recordTime) ?? null),
      submitTime,
      normalizedSubmitTime: isEditableCopyBlankDateTime(submitTime)
        ? null
        : (normalizeEditableCopyDateTime(submitTime) ?? null),
    })
  })

  return { snapshots, initialDocKeys }
}

export function buildEditableCopyDiffOps(
  pristine: PristineEditableDocumentIndex | PristineEditableDocumentSnapshot[],
  draftDocuments: EditableMedicalRecordDocument[],
): EditableCopyDiffBuildResult {
  const snapshots = Array.isArray(pristine) ? pristine : pristine.snapshots
  const initialDocKeys = Array.isArray(pristine)
    ? new Set(pristine.map((item) => item.key).filter(Boolean))
    : pristine.initialDocKeys

  const draftByKey = new Map<string, EditableMedicalRecordDocument>()
  const draftByCompositeKey = new Map<string, EditableMedicalRecordDocument>()
  draftDocuments.forEach((document) => {
    if (document.key && !draftByKey.has(document.key)) {
      draftByKey.set(document.key, document)
    }
    const table = resolveEditableDocumentSourceTable(document)
    const sourceDocumentId = resolveEditableDocumentSourceId(document)
    if (table && sourceDocumentId) {
      const compositeKey = buildPristineDocumentCompositeKey(table, sourceDocumentId)
      if (!draftByCompositeKey.has(compositeKey)) {
        draftByCompositeKey.set(compositeKey, document)
      }
    }
  })

  const deleteOps: TestRecordDiffOp[] = []
  const updateOps: TestRecordDiffOp[] = []
  const insertOps: TestRecordDiffOp[] = []
  const modifiedKeys = new Set<string>()
  const seenCompositeKeys = new Set<string>()
  let invalidRecordTimeDoc: EditableMedicalRecordDocument | undefined
  let invalidSubmitTimeDoc: EditableMedicalRecordDocument | undefined

  for (const snapshot of snapshots) {
    if (seenCompositeKeys.has(snapshot.compositeKey)) continue
    seenCompositeKeys.add(snapshot.compositeKey)

    const matchedDoc =
      (snapshot.key ? draftByKey.get(snapshot.key) : undefined) ||
      draftByCompositeKey.get(snapshot.compositeKey)

    if (!matchedDoc || matchedDoc.enabled === false) {
      deleteOps.push({
        op: 'delete',
        table: snapshot.table,
        source_document_id: snapshot.sourceDocumentId,
        ...(snapshot.title.trim() ? { document_title: snapshot.title.trim() } : {}),
      })
      continue
    }

    const patch: TestRecordDiffPatch = {}
    const currentTitle = String(matchedDoc.title ?? '').trim()
    const pristineTitle = String(snapshot.title ?? '').trim()
    if (currentTitle !== pristineTitle) {
      patch.document_title = currentTitle
    }

    const currentContent = String(matchedDoc.content ?? '')
    if (currentContent !== snapshot.content) {
      patch.record_content = currentContent
    }

    const rawCurrentTime = String(matchedDoc.record_time ?? '')
    if (rawCurrentTime.trim() !== snapshot.recordTime.trim()) {
      if (isEditableCopyBlankDateTime(rawCurrentTime)) {
        if (snapshot.normalizedRecordTime !== null || snapshot.recordTime.trim() !== '') {
          patch.record_time = null
        }
      } else {
        const normalizedCurrent = normalizeEditableCopyDateTime(rawCurrentTime)
        if (!normalizedCurrent) {
          if (!invalidRecordTimeDoc) invalidRecordTimeDoc = matchedDoc
          patch.record_time = rawCurrentTime.trim()
        } else if (normalizedCurrent !== snapshot.normalizedRecordTime) {
          patch.record_time = normalizedCurrent
        }
      }
    }

    const rawCurrentSubmitTime = String(matchedDoc.submit_time ?? '')
    const pristineSubmitTime = String(snapshot.submitTime ?? '')
    const pristineNormalizedSubmitTime = snapshot.normalizedSubmitTime ?? null
    if (rawCurrentSubmitTime.trim() !== pristineSubmitTime.trim()) {
      if (isEditableCopyBlankDateTime(rawCurrentSubmitTime)) {
        if (pristineNormalizedSubmitTime !== null || pristineSubmitTime.trim() !== '') {
          patch.submit_time = null
        }
      } else {
        const normalizedCurrentSubmit = normalizeEditableCopyDateTime(rawCurrentSubmitTime)
        if (!normalizedCurrentSubmit) {
          if (!invalidSubmitTimeDoc) invalidSubmitTimeDoc = matchedDoc
          patch.submit_time = rawCurrentSubmitTime.trim()
        } else if (normalizedCurrentSubmit !== pristineNormalizedSubmitTime) {
          patch.submit_time = normalizedCurrentSubmit
        }
      }
    }

    if (Object.keys(patch).length > 0) {
      const effectiveTitle = currentTitle || pristineTitle
      updateOps.push({
        op: 'update',
        table: snapshot.table,
        source_document_id: snapshot.sourceDocumentId,
        ...(effectiveTitle ? { document_title: effectiveTitle } : {}),
        patch,
      })
      if (matchedDoc.key) {
        modifiedKeys.add(matchedDoc.key)
      }
    }
  }

  for (const document of draftDocuments) {
    const isAdded =
      document.is_new === true ||
      (!resolveEditableDocumentSourceId(document) && !initialDocKeys.has(document.key))
    if (!isAdded) continue
    if (document.enabled === false) continue
    if (!String(document.content || '').trim()) continue

    let normalizedRecordTime: string | null = null
    if (!isEditableCopyBlankDateTime(document.record_time)) {
      const normalized = normalizeEditableCopyDateTime(document.record_time)
      if (!normalized) {
        if (!invalidRecordTimeDoc) invalidRecordTimeDoc = document
        normalizedRecordTime = String(document.record_time || '').trim()
      } else {
        normalizedRecordTime = normalized
      }
    }

    let normalizedSubmitTime: string | undefined
    if (!isEditableCopyBlankDateTime(document.submit_time)) {
      const normalized = normalizeEditableCopyDateTime(document.submit_time)
      if (!normalized) {
        if (!invalidSubmitTimeDoc) invalidSubmitTimeDoc = document
        normalizedSubmitTime = String(document.submit_time || '').trim()
      } else {
        normalizedSubmitTime = normalized
      }
    }

    const table = resolveEditableDocumentInsertTable(document)
    const documentTitle =
      String(document.title || '').trim() || editableDocumentTypeLabel(document.document_type)
    const submitter = String(document.doctor_name || '').trim()
    insertOps.push({
      op: 'insert',
      table,
      row: {
        document_title: documentTitle,
        record_content: String(document.content || ''),
        record_time: normalizedRecordTime,
        ...(normalizedSubmitTime !== undefined ? { submit_time: normalizedSubmitTime } : {}),
        ...(submitter ? { submitter } : {}),
      },
    })
  }

  const ops: TestRecordDiffOp[] = [...deleteOps, ...updateOps, ...insertOps]
  return {
    ops,
    summary: {
      deletedCount: deleteOps.length,
      updatedCount: updateOps.length,
      insertedCount: insertOps.length,
      totalChanges: ops.length,
      modifiedKeys,
    },
    ...(invalidRecordTimeDoc ? { invalidRecordTimeDoc } : {}),
    ...(invalidSubmitTimeDoc ? { invalidSubmitTimeDoc } : {}),
  }
}

export type EditableCopyOrderTypeFilter = 'long' | 'temporary'

export type EditableCopyOrderRow = {
  document: EditableMedicalRecordDocument
  orderId: string
  startTime: string
  plannedEndTime: string
  stopTime: string
  orderType: string
  item: string
  status: string
  orderTypeKey: EditableCopyOrderTypeFilter
}

export function isEditableOrderDocument(
  document?: Partial<EditableMedicalRecordDocument> | null,
): boolean {
  const probe = [document?.document_type, document?.title, document?.source_table, document?.key]
    .map((item) => String(item || '').toLowerCase())
    .join(' ')
  return (
    probe.includes('order') ||
    probe.includes('医嘱') ||
    probe.includes('长期') ||
    probe.includes('临时')
  )
}

function editableOrderContentLines(document: EditableMedicalRecordDocument): string[] {
  return String(document.content || '')
    .split(/\r?\n/u)
    .map((line) => line.trim())
    .filter(Boolean)
}

function resolveEditableOrderKindFromContent(
  document: EditableMedicalRecordDocument,
): EditableCopyOrderTypeFilter | null {
  const firstLine = editableOrderContentLines(document)[0] || ''
  const normalized = firstLine.replace(/\s+/gu, '')
  if (/^长期(医嘱)?[:：]?$/u.test(normalized) || /^长期医嘱[:：]/u.test(normalized)) return 'long'
  if (/^临时(医嘱)?[:：]?$/u.test(normalized) || /^临时医嘱[:：]/u.test(normalized))
    return 'temporary'
  return null
}

export function resolveEditableOrderTypeLabel(document: EditableMedicalRecordDocument): string {
  const kindFromContent = resolveEditableOrderKindFromContent(document)
  if (kindFromContent === 'long') return '长期医嘱'
  if (kindFromContent === 'temporary') return '临时医嘱'
  const probe = [document.document_type, document.title, document.source_table, document.key]
    .map((item) => String(item || '').toLowerCase())
    .join(' ')
  if (probe.includes('临时') || probe.includes('temp')) return '临时医嘱'
  if (probe.includes('长期') || probe.includes('long')) return '长期医嘱'
  if (probe.includes('出院')) return '出院医嘱'
  if (probe.includes('drug') || probe.includes('药')) return '药品医嘱'
  return '医嘱'
}

export function resolveEditableOrderTypeKey(
  document: EditableMedicalRecordDocument,
): EditableCopyOrderTypeFilter {
  const kindFromContent = resolveEditableOrderKindFromContent(document)
  if (kindFromContent) return kindFromContent
  const label = resolveEditableOrderTypeLabel(document)
  if (label.includes('长期')) return 'long'
  if (label.includes('临时')) return 'temporary'
  const probe = [document.document_type, document.title, document.source_table, document.key]
    .map((item) => String(item || '').toLowerCase())
    .join(' ')
  if (probe.includes('long') || probe.includes('长期')) return 'long'
  return 'temporary'
}

function normalizeEditableOrderTimeText(value?: string, fallback = '-'): string {
  const raw = String(value || '').trim()
  if (!raw) return fallback
  if (/[T ]\d{2}:\d{2}.*(?:Z|[+-]\d{2}:?\d{2})$/iu.test(raw)) {
    return formatDocSortTime(raw)
  }
  const matched = raw.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2}))?/u)
  if (matched) {
    return `${matched[1]} ${matched[2]}${matched[3] ? `:${matched[3]}` : ''}`
  }
  return raw.replace('T', ' ').slice(0, 19)
}

function resolveEditableOrderStartTimeValue(document: EditableMedicalRecordDocument): string {
  return document.order_start_time || document.record_time || document.submit_time || ''
}

function resolveEditableOrderStopTimeValue(document: EditableMedicalRecordDocument): string {
  return document.order_stop_time || ''
}

function editableOrderTimeValue(document: EditableMedicalRecordDocument): number {
  const raw = String(resolveEditableOrderStartTimeValue(document) || '').trim()
  if (!raw) return 0
  const normalized = raw.includes('T') ? raw : raw.replace(' ', 'T')
  const hasTimezone = /(?:Z|[+-]\d{2}:?\d{2})$/iu.test(normalized)
  const normalizedWithMilliseconds = normalized.replace(/\.(\d{3})\d+/u, '.$1')
  const candidate = hasTimezone
    ? normalizedWithMilliseconds
    : `${normalizedWithMilliseconds}+08:00`
  const parsed = Date.parse(candidate)
  return Number.isFinite(parsed) ? parsed : 0
}

export function compareEditableOrderDocumentByTimeDesc(
  left: EditableMedicalRecordDocument,
  right: EditableMedicalRecordDocument,
): number {
  return editableOrderTimeValue(right) - editableOrderTimeValue(left)
}

function stripEditableOrderPrefix(value: string): string {
  return value
    .replace(/^(长期医嘱|临时医嘱|医嘱记录|医嘱)[:：]\s*/u, '')
    .replace(/^(长期|临时)(医嘱)?[:：]?\s*/u, '')
    .trim()
}

function isEditableOrderKindLine(value: string): boolean {
  return /^(长期|临时)(医嘱)?[:：]?$/u.test(value.replace(/\s+/gu, ''))
}

function isEditableOrderStatusLine(value: string): boolean {
  return /^(新开|开立|停止|停用|作废|撤销|执行中|已执行|未执行)$/u.test(value.trim())
}

function isEditableOrderCategoryLine(value: string): boolean {
  return /^(用药|药品|护理|治疗|处置|检查|检验|手术|麻醉|输血|会诊|康复|膳食|嘱托|其他)$/u.test(
    value.trim(),
  )
}

function resolveEditableOrderCategoryText(document: EditableMedicalRecordDocument): string {
  const category = String(document.order_category || '').trim()
  if (category) return category === '药品' ? '用药' : category
  const lines = editableOrderContentLines(document)
    .map((line) => stripEditableOrderPrefix(line))
    .filter(Boolean)
  const explicitCategory = lines.find((line) => isEditableOrderCategoryLine(line))
  if (explicitCategory) return explicitCategory === '药品' ? '用药' : explicitCategory

  const probe = [
    document.document_type,
    document.title,
    document.source_table,
    document.key,
    document.content,
  ]
    .map((item) => String(item || '').toLowerCase())
    .join(' ')
  if (probe.includes('drug') || probe.includes('药')) return '用药'
  if (probe.includes('nursing') || probe.includes('护理')) return '护理'
  if (probe.includes('blood') || probe.includes('输血')) return '输血'
  if (probe.includes('exam') || probe.includes('检查')) return '检查'
  if (probe.includes('lab') || probe.includes('检验')) return '检验'
  if (probe.includes('surg') || probe.includes('手术')) return '手术'
  return '医嘱'
}

function resolveEditableOrderItemText(document: EditableMedicalRecordDocument): string {
  if (document.order_item?.trim()) return document.order_item.trim()
  const lines = editableOrderContentLines(document)
    .map((line) => stripEditableOrderPrefix(line))
    .filter(
      (line) => Boolean(line) && !isEditableOrderKindLine(line) && !isEditableOrderStatusLine(line),
    )
  const category = lines.find((line) => isEditableOrderCategoryLine(line))
  const candidateLines =
    category && lines.length > 1 ? lines.filter((line) => line !== category) : lines
  const firstLine =
    candidateLines[0] || stripEditableOrderPrefix(document.title || document.document_type || '')
  if (!firstLine || isEditableOrderKindLine(firstLine)) return '-'
  return firstLine.replace(/\s+/gu, ' ').slice(0, 80)
}

const ORDER_STOP_TOKEN_PATTERN =
  /(?:^|[\s，,;；。:：（）()])(?:已停|停嘱|停用|停止医嘱|停用医嘱|停止执行)(?:$|[\s，,;；。:：（）()])/u

function resolveEditableOrderStatus(document: EditableMedicalRecordDocument): string {
  if (document.enabled === false) return '不写入'
  if (document.order_status?.trim()) return document.order_status.trim()
  const lines = editableOrderContentLines(document).map((line) => stripEditableOrderPrefix(line))
  const explicitStatus = lines.find((line) => isEditableOrderStatusLine(line))
  if (explicitStatus) return explicitStatus
  const text = `${document.title || ''} ${document.content || ''}`.toLowerCase()
  if (text.includes('作废')) return '作废'
  if (text.includes('撤销')) return '撤销'
  const sanitizedForStop = text.replace(/停止时间(?:及|：|:|\s|$)/gu, '')
  if (
    sanitizedForStop.includes('停止') ||
    sanitizedForStop.includes('停用') ||
    ORDER_STOP_TOKEN_PATTERN.test(sanitizedForStop)
  ) {
    return '停止'
  }
  if (text.includes('新开') || text.includes('开立') || document.is_new) return '新开'
  if (text.includes('执行')) return '执行中'
  return '新开'
}

export function parseEditableOrderRow(
  document: EditableMedicalRecordDocument,
): EditableCopyOrderRow {
  const orderTypeKey = resolveEditableOrderTypeKey(document)
  return {
    document,
    orderId: document.order_id?.trim() || '',
    startTime: normalizeEditableOrderTimeText(resolveEditableOrderStartTimeValue(document)),
    stopTime: normalizeEditableOrderTimeText(resolveEditableOrderStopTimeValue(document), ''),
    plannedEndTime: formatPlannedOrderEndTime(document.order_planned_end_time),
    orderType: resolveEditableOrderCategoryText(document),
    item: resolveEditableOrderItemText(document),
    status: resolveEditableOrderStatus(document),
    orderTypeKey,
  }
}

export function editableDocumentTypeLabel(documentType: string): string {
  return (
    testRecordDocumentTypeOptions.find((option) => option.value === documentType)?.label ||
    documentType ||
    '文书'
  )
}

export function editableCopyDocumentGroupKey(document: EditableMedicalRecordDocument): string {
  const probe = `${document.document_type || ''} ${document.title || ''}`.toLowerCase()
  if (isEditableOrderDocument(document)) return 'order'
  if (probe.includes('入院')) return 'admission'
  if (probe.includes('病程') || probe.includes('查房') || probe.includes('course')) return 'course'
  if (
    probe.includes('手术') ||
    probe.includes('麻醉') ||
    probe.includes('surg') ||
    probe.includes('anesthesia')
  ) {
    return 'surgery'
  }
  if (
    probe.includes('检查') ||
    probe.includes('检验') ||
    probe.includes('报告') ||
    probe.includes('影像') ||
    probe.includes('培养') ||
    probe.includes('lab') ||
    probe.includes('exam')
  ) {
    return 'exam_lab'
  }
  return 'other'
}

export function editableCopyDocumentGroupLabel(key: string): string {
  const labels: Record<string, string> = {
    admission: '入院记录',
    course: '病程记录',
    order: '医嘱',
    surgery: '手术麻醉',
    exam_lab: '检查检验',
    other: '其他文书',
  }
  return labels[key] || '其他文书'
}

export function formatEditableCopyDocumentMeta(
  document: EditableMedicalRecordDocument,
  options?: { modified?: boolean },
): string {
  const timeText = document.record_time || '未返回时间'
  const lengthText = `${String(document.content || '').trim().length}字`
  const stateText =
    document.enabled === false
      ? '已从副本删除'
      : document.is_new
        ? '新增'
        : options?.modified
          ? '已修改'
          : '源文书'
  return `${timeText} · ${lengthText} · ${stateText}`
}

export function formatEditableCopyOrderGroupMeta(
  documents: EditableMedicalRecordDocument[],
): string {
  const longCount = documents.filter(
    (document) => resolveEditableOrderTypeKey(document) === 'long',
  ).length
  const temporaryCount = documents.filter(
    (document) => resolveEditableOrderTypeKey(document) === 'temporary',
  ).length
  return `长期 ${longCount} 条 · 临时 ${temporaryCount} 条`
}

export type ExtractedDeepCloneCopyMeta = {
  cloneMode: 'deep_clone_diff'
  tablesCopiedCount: number | null
  rowsCopiedCount: number | null
  diffReceipt: CopyDiffReceiptEntry[]
  sourcePoolId: string
  sourcePoolName: string
  sourceRecordId: string
  sourceItemIds: string[]
  sourceVisitId: string
  sourceInstituteId: string
  sourcePatientId: string
  sourceRecordLabel: string
}

function toFiniteNumberOrNull(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if (typeof value === 'string' && value.trim()) {
    const parsed = Number(value.trim())
    if (Number.isFinite(parsed)) return parsed
  }
  return null
}

function normalizeDiffReceiptEntries(raw: unknown): CopyDiffReceiptEntry[] {
  if (!Array.isArray(raw)) return []
  return raw
    .filter((entry): entry is Record<string, unknown> => Boolean(entry && typeof entry === 'object'))
    .map((entry) => ({
      op: String(entry.op || '').trim(),
      table: String(entry.table || '').trim(),
      affected_rows: toFiniteNumberOrNull(entry.affected_rows),
      source_document_id:
        typeof entry.source_document_id === 'string' ? entry.source_document_id : null,
      target_document_id:
        typeof entry.target_document_id === 'string' ? entry.target_document_id : null,
      document_title: typeof entry.document_title === 'string' ? entry.document_title : null,
      title: typeof entry.title === 'string' ? entry.title : null,
      patched_fields: Array.isArray(entry.patched_fields)
        ? entry.patched_fields.filter((field): field is string => typeof field === 'string')
        : null,
      patch:
        entry.patch && typeof entry.patch === 'object' && !Array.isArray(entry.patch)
          ? (entry.patch as Record<string, unknown>)
          : null,
      row:
        entry.row && typeof entry.row === 'object' && !Array.isArray(entry.row)
          ? (entry.row as Record<string, unknown>)
          : null,
    }))
    .filter((entry) => Boolean(entry.op || entry.table))
}

function sanitizeSourceLabelSegment(value: unknown): string {
  const text = String(value || '').trim()
  if (!text || text === '-' || text === '[已脱敏]') return ''
  return text
}

export function extractDeepCloneCopyMeta(
  record?: ManualSamplePoolRecord | null,
  cachedMeta?: ExtractedDeepCloneCopyMeta | null,
): ExtractedDeepCloneCopyMeta | null {
  const payloads: Array<Record<string, unknown>> = []
  if (record) {
    const directPayload = (record as ManualSamplePoolRecord & { raw_payload?: unknown }).raw_payload
    if (directPayload && typeof directPayload === 'object' && !Array.isArray(directPayload)) {
      payloads.push(directPayload as Record<string, unknown>)
    }
    for (const item of record.sample_items || []) {
      if (item?.raw_payload && typeof item.raw_payload === 'object' && !Array.isArray(item.raw_payload)) {
        payloads.push(item.raw_payload as Record<string, unknown>)
      }
    }
  }

  const deepClonePayload = payloads.find(
    (payload) => String(payload.clone_mode || '').trim() === 'deep_clone_diff',
  )
  if (!deepClonePayload && !cachedMeta) {
    return null
  }

  const rawSourceRecord =
    deepClonePayload?.source_record &&
    typeof deepClonePayload.source_record === 'object' &&
    !Array.isArray(deepClonePayload.source_record)
      ? (deepClonePayload.source_record as Record<string, unknown>)
      : null

  const tablesCopiedCount =
    toFiniteNumberOrNull(deepClonePayload?.tables_copied_count) ??
    cachedMeta?.tablesCopiedCount ??
    null
  const rowsCopiedCount =
    toFiniteNumberOrNull(deepClonePayload?.rows_copied_count) ??
    cachedMeta?.rowsCopiedCount ??
    null
  const parsedReceipt = deepClonePayload
    ? normalizeDiffReceiptEntries(deepClonePayload.diff_receipt)
    : []
  const diffReceipt =
    parsedReceipt.length > 0 || !cachedMeta?.diffReceipt?.length
      ? parsedReceipt
      : cachedMeta.diffReceipt

  const sourcePoolId =
    String(rawSourceRecord?.source_pool_id || '').trim() || cachedMeta?.sourcePoolId || ''
  const sourcePoolName =
    String(rawSourceRecord?.source_pool_name || '').trim() || cachedMeta?.sourcePoolName || ''
  const sourceRecordId =
    String(rawSourceRecord?.source_record_id || '').trim() || cachedMeta?.sourceRecordId || ''
  const payloadItemIds = Array.isArray(rawSourceRecord?.source_item_ids)
    ? Array.from(
        new Set(
          rawSourceRecord.source_item_ids
            .map((itemId) => String(itemId || '').trim())
            .filter(Boolean),
        ),
      )
    : []
  const sourceItemIds =
    payloadItemIds.length > 0 ? payloadItemIds : [...(cachedMeta?.sourceItemIds || [])]
  const sourceVisitId =
    String(rawSourceRecord?.source_visit_id || '').trim() || cachedMeta?.sourceVisitId || ''
  const sourceInstituteId =
    String(rawSourceRecord?.source_institute_id || '').trim() ||
    cachedMeta?.sourceInstituteId ||
    ''
  const sourcePatientId =
    String(rawSourceRecord?.source_patient_id || '').trim() || cachedMeta?.sourcePatientId || ''

  const labelFromPayload = [
    sanitizeSourceLabelSegment(rawSourceRecord?.source_patient_name),
    sanitizeSourceLabelSegment(rawSourceRecord?.source_department),
    sanitizeSourceLabelSegment(sourcePoolName),
    sanitizeSourceLabelSegment(sourceVisitId),
  ]
    .filter(Boolean)
    .filter((value, index, all) => all.indexOf(value) === index)
    .join(' · ')

  const sourceRecordLabel =
    cachedMeta?.sourceRecordLabel || labelFromPayload || sourceVisitId || ''

  return {
    cloneMode: 'deep_clone_diff',
    tablesCopiedCount,
    rowsCopiedCount,
    diffReceipt,
    sourcePoolId,
    sourcePoolName,
    sourceRecordId,
    sourceItemIds,
    sourceVisitId,
    sourceInstituteId,
    sourcePatientId,
    sourceRecordLabel,
  }
}

export function buildCachedDeepCloneCopyMeta(input: {
  tablesCopiedCount: number | null
  rowsCopiedCount: number | null
  diffReceipt: TestRecordDiffReceiptEntry[]
  sourcePoolId: string
  sourcePoolName: string
  sourceRecord: ManualSamplePoolRecord
}): ExtractedDeepCloneCopyMeta {
  const sourceVisitId = String(input.sourceRecord.matched_visit_id || '').trim()
  const sourceItemIds = Array.from(
    new Set(
      (input.sourceRecord.sample_item_ids || [])
        .map((itemId) => String(itemId || '').trim())
        .filter(Boolean),
    ),
  )
  const sourceRecordLabel = [
    sanitizeSourceLabelSegment(input.sourceRecord.patient_name),
    sanitizeSourceLabelSegment(input.sourceRecord.department),
    sanitizeSourceLabelSegment(sourceVisitId),
  ]
    .filter(Boolean)
    .join(' · ')
  return {
    cloneMode: 'deep_clone_diff',
    tablesCopiedCount: input.tablesCopiedCount,
    rowsCopiedCount: input.rowsCopiedCount,
    diffReceipt: normalizeDiffReceiptEntries(input.diffReceipt),
    sourcePoolId: String(input.sourcePoolId || '').trim(),
    sourcePoolName: String(input.sourcePoolName || '').trim(),
    sourceRecordId: String(input.sourceRecord.id || '').trim(),
    sourceItemIds,
    sourceVisitId,
    sourceInstituteId: String(input.sourceRecord.matched_institute_id || '').trim(),
    sourcePatientId: String(input.sourceRecord.matched_patient_id || '').trim(),
    sourceRecordLabel: sourceRecordLabel || sourceVisitId,
  }
}

/**
 * 提取可用于后端精确 `item_id` 查询的来源样本行 ID。
 * 严禁把住院号或三坐标拼接键当作样本行 ID 进行模糊搜索。
 */
export function resolveSourceSampleRowIdForLookup(meta: ExtractedDeepCloneCopyMeta): string {
  const firstSavedItemId = (meta.sourceItemIds || [])
    .map((value) => String(value || '').trim())
    .find(Boolean)
  if (firstSavedItemId) {
    return firstSavedItemId
  }
  const recordId = String(meta.sourceRecordId || '').trim()
  if (recordId.startsWith('id:')) {
    return recordId.slice(3).trim()
  }
  return ''
}

export type VerifiedSourceBaselineTarget = {
  instituteId: string
  patientId: string
  visitId: string
  sourceRecordLabel: string
}

/**
 * 严格校验按样本行 ID 查回的原卷行：
 * 1. 返回列表必须唯一命中目标行 ID（拒绝 0 条、多条或首个兜底）；
 * 2. 必须具备完整三坐标且非 CUSTOMER_TEST；
 * 3. 若副本元数据已保存机构号、患者号、住院号或三坐标键，逐项核对必须完全一致。
 */
export function verifyUniqueSourceBaselineItem(
  meta: ExtractedDeepCloneCopyMeta,
  expectedRowId: string,
  items: readonly ManualSamplePoolItem[] | null | undefined,
): VerifiedSourceBaselineTarget | null {
  const normalizedRowId = String(expectedRowId || '').trim()
  if (!normalizedRowId || !Array.isArray(items) || items.length !== 1) {
    return null
  }
  const matched = items[0]
  if (!matched || String(matched.id || '').trim() !== normalizedRowId) {
    return null
  }
  const expectedPoolId = String(meta.sourcePoolId || '').trim()
  const matchedPoolId = String(matched.pool_id || '').trim()
  if (expectedPoolId && matchedPoolId && matchedPoolId !== expectedPoolId) {
    return null
  }

  const instituteId = String(matched.matched_institute_id || '').trim()
  const patientId = String(matched.matched_patient_id || '').trim()
  const visitId = String(matched.matched_visit_id || '').trim()
  if (!instituteId || !patientId || !visitId || instituteId === 'CUSTOMER_TEST') {
    return null
  }

  if (meta.sourceInstituteId && instituteId !== meta.sourceInstituteId) {
    return null
  }
  if (meta.sourcePatientId && patientId !== meta.sourcePatientId) {
    return null
  }
  if (meta.sourceVisitId && visitId !== meta.sourceVisitId) {
    return null
  }

  const recordId = String(meta.sourceRecordId || '').trim()
  if (recordId && !recordId.startsWith('id:')) {
    const parts = recordId.includes('::')
      ? recordId.split('::')
      : recordId.includes('|')
        ? recordId.split('|')
        : []
    if (parts.length === 3) {
      const [recInst, recPat, recVisit] = parts.map((part) => part.trim())
      if (
        (recInst && recInst !== instituteId) ||
        (recPat && recPat !== patientId) ||
        (recVisit && recVisit !== visitId)
      ) {
        return null
      }
    }
  }

  const labelParts = [
    sanitizeSourceLabelSegment(matched.patient_name),
    sanitizeSourceLabelSegment(matched.department),
    visitId,
  ].filter(Boolean)
  const sourceRecordLabel = labelParts.length
    ? labelParts.join(' · ')
    : meta.sourceRecordLabel || visitId

  return {
    instituteId,
    patientId,
    visitId,
    sourceRecordLabel,
  }
}
