import type { EditableMedicalRecordDocument, EditableMedicalRecordSection } from './types'
import {
  resolveMedicalDocumentGroup,
  resolveMedicalDocumentTitle,
  resolveMedicalDocumentTypeLabel,
  type MedicalDocumentGroup,
} from '../utils/medicalDocumentTaxonomy'

export { resolveMedicalDocumentGroup, resolveMedicalDocumentTitle, resolveMedicalDocumentTypeLabel }
export type { MedicalDocumentGroup }

const beijingClock = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
})

export function formatSeniorClock(value: unknown): string {
  if (typeof value !== 'string' || !value.trim()) return ''
  const normalized = value.trim().replace(' ', 'T')
  const zoned = /(?:Z|[+-]\d{2}:?\d{2})$/iu.test(normalized) ? normalized : normalized + '+08:00'
  const date = new Date(zoned)
  return Number.isFinite(date.getTime()) ? beijingClock.format(date) : ''
}

export function seniorDirectoryClock(row: Record<string, unknown>, submitTime: string): Pick<
  EditableMedicalRecordDocument, 'directory_time' | 'directory_time_source'
> {
  const source = row.directory_time_source
  if (source === 'missing') {
    return { directory_time: '', directory_time_source: 'missing' }
  }
  const returned = formatSeniorClock(row.directory_time)
  const fraction = typeof row.directory_time === 'string' ? row.directory_time.match(/\.(\d+)/u)?.[1] : ''
  const sortClock = fraction ? returned + '.' + fraction.padEnd(6, '0') : returned
  if (returned && (source === 'clinical' || source === 'submit' || source === 'update')) {
    return { directory_time: sortClock, directory_time_source: source }
  }
  const submitted = formatSeniorClock(submitTime)
  if (submitted) return { directory_time: submitted, directory_time_source: 'submit' }
  const updated = formatSeniorClock(row.update_time || row.last_modified_datetime ||
    (row.record_time_source === 'fallback_display_time' ? row.sort_time : ''))
  return updated ? { directory_time: updated, directory_time_source: 'update' }
    : { directory_time: '', directory_time_source: 'missing' }
}

export function resolveMedicalDocumentTime(document: EditableMedicalRecordDocument): string {
  if (document.directory_time_source) return document.directory_time || ''
  return String(document.record_time || document.submit_time || '').trim()
}

export function resolveMedicalDocumentTimeLabel(document: EditableMedicalRecordDocument): string {
  if (document.directory_time_source) {
    return { clinical: '记录时间（Clinical）', submit: '提交时间', update: '更新时间', missing: '时间未提供' }[document.directory_time_source]
  }
  return document.record_time_source === 'source_submit_time' ||
    (!String(document.record_time || '').trim() && Boolean(document.submit_time?.trim()))
    ? '提交时间'
    : '记录时间'
}

export function formatMedicalDocumentTime(value?: string): string {
  const normalized = String(value || '').trim()
  if (!normalized) return '未返回时间'
  return normalized
    .replace('T', ' ')
    .replace(/(?:Z|[+-]\d{2}:?\d{2})$/u, '')
    .slice(0, 19)
}

export function medicalDocumentHasContent(document: EditableMedicalRecordDocument): boolean {
  if (document.has_content === true) return true
  if (String(document.content || '').trim()) return true
  return Boolean(document.sections?.some((section) => String(section.text || '').trim()))
}

export function isMedicalOrderDocument(document: EditableMedicalRecordDocument): boolean {
  return resolveMedicalDocumentGroup(document).key === 'orders'
}

const GENERIC_SECTION_LABELS = new Set([
  '正文',
  '记录内容',
  '文书内容',
  '基础信息',
  'content',
  'text',
  'recordcontent',
])

function normalizeSectionText(value: string): string {
  return value.normalize('NFKC').replace(/\s+/gu, '').trim()
}

function isGenericSectionLabel(value: string): boolean {
  const normalized = value
    .normalize('NFKC')
    .replace(/[\s_-]+/gu, '')
    .trim()
    .toLowerCase()
  return GENERIC_SECTION_LABELS.has(normalized)
}

/** 去掉源系统在章节正文首行重复输出的章节标题。 */
export function displayMedicalDocumentSectionText(section: EditableMedicalRecordSection): string {
  const text = String(section.text || '').trim()
  if (!text) return '未记录'
  const lines = text.split(/\r?\n/u)
  const normalizeLine = (value: string) => value.replace(/\s+/gu, '').replace(/[：:]+$/u, '')
  if (
    lines.length > 1 &&
    normalizeLine(lines[0] || '') === normalizeLine(String(section.label || ''))
  ) {
    return lines.slice(1).join('\n').trim() || '未记录'
  }
  return text
}

/** 只整理诊断章节的显式字段及编号，不推断主次诊断或改动原始数据。 */
export function formatDiagnosisSection(label: string, text: string): string {
  if (!label.includes('诊断') || !/诊断类型\s*[:：]/u.test(text)) return text
  return text
    .replace(/\s*(诊断类型|第一诊断|主要诊断|主诊断|其他诊断|诊断时间)\s*[:：]\s*/gu, '\n$1：')
    .split('\n')
    .map((line) => {
      if (!/^(第一诊断|主要诊断|主诊断|其他诊断)：/u.test(line)) return line
      // 仅拆分明确的连续编号；不把 L1、L3、L4 或小数当作列表编号。
      const items = line.match(/(?:^|[：\s；;])\d+[.、．](?!\d)/gu)
      if (!items || items.length < 2) return line
      return line.replace(/([：\s；;])(?=\d+[.、．](?!\d))/gu, (separator) =>
        separator === '：' ? '：\n' : '\n',
      )
    })
    .join('\n')
    .trim()
}

/** 将系统装配的初步诊断恢复为单一标题，保留诊断正文和原有顺序。 */
export function resolvePreliminaryDiagnosisDisplay(
  section: EditableMedicalRecordSection,
  text = displayMedicalDocumentSectionText(section),
): { label: string; text: string } | null {
  if (
    section.key !== 'admission_record_diagnosis' &&
    section.key !== 'first_course_record_diagnosis'
  ) {
    return null
  }

  const [type, ...lines] = formatDiagnosisSection(section.label, text).split('\n')
  if (type !== '诊断类型：初步诊断') return null

  const body = lines
    .map((line) => line.replace(/^(第一诊断|主要诊断|主诊断|其他诊断)：/u, '').trim())
    .filter(Boolean)
    .join('\n')

  // 仅补齐从 1 开始的连续顿号编号换行，避开 L3、等诊断自身的编号。
  const markers = [...body.matchAll(/(?<![a-z0-9])([1-9]\d*)、/giu)]
  const hasContinuousList =
    markers.length > 1 &&
    markers[0].index === 0 &&
    markers.every((marker, index) => Number(marker[1]) === index + 1)

  return {
    label: '初步诊断',
    text: hasContinuousList
      ? markers
          .map((marker, index) => body.slice(marker.index, markers[index + 1]?.index).trim())
          .join('\n')
      : body,
  }
}

/**
 * 源系统可能同时返回结构化章节和“正文”投影；正文相同则属于同一份文书内容。
 * 这里只做展示层去重，不改变文书正文、字段或质控输入。
 */
export function deduplicateMedicalDocumentSections(
  sections: EditableMedicalRecordSection[],
): EditableMedicalRecordSection[] {
  const result: EditableMedicalRecordSection[] = []
  const indexByText = new Map<string, number>()

  sections.forEach((section) => {
    const text = String(section.text || '').trim()
    const signature = normalizeSectionText(text)
    if (!signature) {
      result.push(section)
      return
    }

    const existingIndex = indexByText.get(signature)
    if (existingIndex === undefined) {
      indexByText.set(signature, result.length)
      result.push(section)
      return
    }

    const existing = result[existingIndex]
    if (
      existing &&
      isGenericSectionLabel(String(existing.label || '')) &&
      !isGenericSectionLabel(String(section.label || ''))
    ) {
      result[existingIndex] = section
    }
  })

  return result
}
