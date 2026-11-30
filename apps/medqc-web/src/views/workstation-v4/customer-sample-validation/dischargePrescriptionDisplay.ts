import type {
  DischargePrescriptionGroup,
  DischargePrescriptionItem,
  EditableMedicalRecordDocument,
} from './types'
import {
  deduplicateMedicalDocumentSections,
  displayMedicalDocumentSectionText,
} from './medicalDocumentDisplay'

export const DISCHARGE_PRESCRIPTION_DOC_KEY = '__discharge_prescription__'

export type Discharge080102CompareContext = {
  targetDrugNames: string[]
  quotes: string[]
  summaryText: string
}

export type DischargePrescriptionCandidateItem = {
  itemKey: string
  prescriptionId: string
  drugName: string
  specification: string
  singleDoseDisplay: string
  route: string
  frequency: string
}

export type DischargePrescriptionMatchResult = {
  mode: 'unique' | 'candidates' | 'none'
  focusedItemKey: string
  matchedItemKeys: string[]
  candidateItems: DischargePrescriptionCandidateItem[]
  reasonText: string
}

export function isDischarge080102Rule(ruleId?: string): boolean {
  return String(ruleId || '').trim().toUpperCase() === 'LX0609-08-01-02'
}

function normalizeDrugIdentity(value?: string): string {
  return String(value || '')
    .normalize('NFKC')
    .replace(/\s+/gu, '')
    .toLowerCase()
}

function stripDrugBrackets(value?: string): string {
  return normalizeDrugIdentity(String(value || '').replace(/[（(][^）)]*[）)]/gu, ''))
}

const STRENGTH_TOKEN_RE =
  /(\d+(?:\.\d+)?)\s*(mg|g|ug|μg|µg|ml|l|iu|万u|u|单位|丸|片|粒|袋|支|滴|喷|贴|%)/giu

function normalizeStrengthToken(numberRaw: string, unitRaw: string): string {
  const numeric = Number(numberRaw)
  const normalizedNum = Number.isFinite(numeric) ? String(numeric) : numberRaw
  const unit = unitRaw.normalize('NFKC').toLowerCase().replace('µ', 'μ')
  return `${normalizedNum}${unit}`
}

function extractStrengthTokens(text?: string): string[] {
  const normalized = String(text || '').normalize('NFKC')
  if (!normalized) return []
  const tokens: string[] = []
  const seen = new Set<string>()
  for (const match of normalized.matchAll(STRENGTH_TOKEN_RE)) {
    const token = normalizeStrengthToken(match[1] || '', match[2] || '')
    if (token && !seen.has(token)) {
      seen.add(token)
      tokens.push(token)
    }
  }
  return tokens
}

function extractBracketedStrengthTokens(value?: string): string[] {
  const raw = String(value || '')
  const bracketMatches = raw.match(/[（(][^）)]*[）)]/gu) || []
  const tokens: string[] = []
  const seen = new Set<string>()
  for (const segment of bracketMatches) {
    for (const token of extractStrengthTokens(segment)) {
      if (!seen.has(token)) {
        seen.add(token)
        tokens.push(token)
      }
    }
  }
  return tokens
}

type ItemMatchKind = 'exact' | 'ambiguous' | 'none'

function classifyItemDrugMatch(target: string, item: DischargePrescriptionItem): ItemMatchKind {
  const normalizedTarget = normalizeDrugIdentity(target)
  if (!normalizedTarget) return 'none'

  const nameCandidates = [item.drug_name, item.generic_name, item.brand_name].filter(
    (name): name is string => Boolean(name && name.trim()),
  )
  if (!nameCandidates.length) return 'none'

  const exactNameMatched = nameCandidates.some(
    (candidate) => normalizeDrugIdentity(candidate) === normalizedTarget,
  )
  const strippedTarget = stripDrugBrackets(target)
  const baseMatched =
    exactNameMatched ||
    Boolean(
      strippedTarget &&
        nameCandidates.some((candidate) => stripDrugBrackets(candidate) === strippedTarget),
    )
  if (!baseMatched) return 'none'

  const targetStrengthTokens = extractBracketedStrengthTokens(target)
  if (!targetStrengthTokens.length) {
    return 'exact'
  }

  // 即使药名完全相等，也必须先核对结构化规格列，避免“药名写 5mg、规格列写 10mg/片”误判唯一高亮。
  const structuredSpecTokens = new Set<string>(extractStrengthTokens(item.specification))
  const nameSpecTokens = new Set<string>()
  for (const candidate of nameCandidates) {
    for (const token of extractStrengthTokens(candidate)) {
      nameSpecTokens.add(token)
    }
  }

  if (structuredSpecTokens.size > 0) {
    const structuredMatches = targetStrengthTokens.every((token) => structuredSpecTokens.has(token))
    if (!structuredMatches) return 'none'
    if (nameSpecTokens.size > 0) {
      const nameMatches = targetStrengthTokens.every((token) => nameSpecTokens.has(token))
      if (!nameMatches) return 'none'
    }
    return 'exact'
  }

  if (nameSpecTokens.size > 0) {
    const nameMatches = targetStrengthTokens.every((token) => nameSpecTokens.has(token))
    return nameMatches ? 'exact' : 'none'
  }

  // 规格缺失时单次服用剂量（如服半片 2.5mg）不足以确定每片规格，保留同名候选供人工核对，不自动高亮。
  return 'ambiguous'
}

export function extractDischarge080102CompareContext(
  facts?: Record<string, unknown>,
  conclusion?: string,
): Discharge080102CompareContext {
  const targetDrugNames: string[] = []
  const seenNames = new Set<string>()
  const quotes: string[] = []
  const seenQuotes = new Set<string>()

  const pushDrugName = (raw: unknown) => {
    if (typeof raw !== 'string') return
    const name = raw.trim()
    if (!name || name.length > 160) return
    const identity = normalizeDrugIdentity(name)
    if (!identity || seenNames.has(identity)) return
    seenNames.add(identity)
    targetDrugNames.push(name)
  }

  if (facts && typeof facts === 'object' && !Array.isArray(facts)) {
    const missingDrugNames = facts.missing_drug_names
    if (Array.isArray(missingDrugNames)) {
      missingDrugNames.forEach(pushDrugName)
    }

    // 兼容 0799a98ab 逐药剂量提示（存在时消费，不存在时不推断）。
    const medicationIssues = facts.medication_issues
    if (Array.isArray(medicationIssues)) {
      for (const issue of medicationIssues) {
        if (!issue || typeof issue !== 'object' || Array.isArray(issue)) continue
        const row = issue as Record<string, unknown>
        pushDrugName(row.drug_name)
        const quote = typeof row.quote === 'string' ? row.quote.trim() : ''
        if (quote && !seenQuotes.has(quote)) {
          seenQuotes.add(quote)
          quotes.push(quote)
        }
      }
    }
  }

  return {
    targetDrugNames,
    quotes,
    summaryText: String(conclusion || '').trim(),
  }
}

function toCandidateItem(
  group: DischargePrescriptionGroup,
  item: DischargePrescriptionItem,
): DischargePrescriptionCandidateItem {
  return {
    itemKey: item.item_key,
    prescriptionId: group.prescription_id,
    drugName: item.drug_name || '未提供',
    specification: item.specification || '未提供',
    singleDoseDisplay: item.single_dose_display || '未提供',
    route: item.route || '未提供',
    frequency: item.frequency || '未提供',
  }
}

export function matchDischargePrescriptionRows(
  prescriptions: DischargePrescriptionGroup[],
  targetDrugNames: string[],
): DischargePrescriptionMatchResult {
  const cleanTargets = targetDrugNames.map((name) => name.trim()).filter(Boolean)
  if (!cleanTargets.length) {
    return {
      mode: 'none',
      focusedItemKey: '',
      matchedItemKeys: [],
      candidateItems: [],
      reasonText: '当前结果未指定具体药品明细，已展示完整出院带药处方供核对。',
    }
  }

  const exactMatches: Array<{ group: DischargePrescriptionGroup; item: DischargePrescriptionItem }> = []
  const ambiguousMatches: Array<{ group: DischargePrescriptionGroup; item: DischargePrescriptionItem }> = []
  for (const group of prescriptions) {
    for (const item of group.items) {
      let best: ItemMatchKind = 'none'
      for (const target of cleanTargets) {
        const kind = classifyItemDrugMatch(target, item)
        if (kind === 'exact') {
          best = 'exact'
          break
        }
        if (kind === 'ambiguous') {
          best = 'ambiguous'
        }
      }
      if (best === 'exact') {
        exactMatches.push({ group, item })
      } else if (best === 'ambiguous') {
        ambiguousMatches.push({ group, item })
      }
    }
  }

  if (exactMatches.length === 1 && ambiguousMatches.length === 0 && cleanTargets.length === 1) {
    const only = exactMatches[0]
    return {
      mode: 'unique',
      focusedItemKey: only.item.item_key,
      matchedItemKeys: [only.item.item_key],
      candidateItems: [toCandidateItem(only.group, only.item)],
      reasonText: `已定位到「${only.item.drug_name || cleanTargets[0]}」所在处方明细，下方保留完整药单。`,
    }
  }

  const combined = [...exactMatches, ...ambiguousMatches]
  if (combined.length >= 1) {
    return {
      mode: 'candidates',
      focusedItemKey: '',
      matchedItemKeys: combined.map(({ item }) => item.item_key),
      candidateItems: combined.map(({ group, item }) => toCandidateItem(group, item)),
      reasonText:
        combined.length === 1
          ? '目标药品含规格限定而处方明细未标注规格，未自动高亮，请核对下方候选项。'
          : `匹配到 ${combined.length} 条候选处方明细（存在同名多条或多项结果），未自动选定首条，请选择候选项核对。`,
    }
  }

  return {
    mode: 'none',
    focusedItemKey: '',
    matchedItemKeys: [],
    candidateItems: [],
    reasonText: '未在有效出院带药处方中唯一匹配到指定药品（或规格不一致），已展示完整处方药单供核对。',
  }
}

export type DischargeOrderSectionLocation = {
  sectionKey: string
  headingRange: { start: number; end: number } | null
  sectionRange: { start: number; end: number } | null
}

export function findDischargeOrderSectionLocation(
  document: EditableMedicalRecordDocument,
): DischargeOrderSectionLocation {
  const content = String(document.content || '')
  const sections = deduplicateMedicalDocumentSections(document.sections || [])

  const matchedSectionIndex = sections.findIndex((section) => {
    const key = normalizeDrugIdentity(section.key)
    const field = normalizeDrugIdentity(section.source_field)
    return (
      key === 'discharge_order' ||
      key === 'discharge_medications' ||
      field === 'discharge_order' ||
      field === 'discharge_medications'
    )
  })
  const resolvedIndex =
    matchedSectionIndex >= 0
      ? matchedSectionIndex
      : sections.findIndex((section) => /出院医嘱|出院带药|用药指导/u.test(String(section.label || '')))

  if (resolvedIndex >= 0) {
    let cursor = 0
    let sectionRange: { start: number; end: number } | null = null
    for (let idx = 0; idx < sections.length; idx += 1) {
      const text = displayMedicalDocumentSectionText(sections[idx])
      const start = text ? content.indexOf(text, cursor) : -1
      if (start >= 0) {
        cursor = start + text.length
        if (idx === resolvedIndex) {
          sectionRange = { start, end: start + text.length }
          break
        }
      }
    }
    return {
      sectionKey: sections[resolvedIndex].key,
      headingRange: null,
      sectionRange,
    }
  }

  const headingMatch =
    /(?:^|\n)([ \t]*(?:[一二三四五六七八九十\d]+[、.．]\s*)?(?:出院医嘱|出院带药|用药指导)[^\n]{0,20})/u.exec(
      content,
    )
  if (headingMatch && headingMatch[1]) {
    const start = headingMatch.index + (headingMatch[0].startsWith('\n') ? 1 : 0)
    const end = start + headingMatch[1].length
    const remainder = content.slice(end)
    const nextHeading =
      /\n[ \t]*(?:[一二三四五六七八九十]+[、.．]|主诉|现病史|入院情况|诊疗经过|出院诊断|出院情况|随访计划|医师签名)[^\n]{0,20}(?:\n|[：:])/u.exec(
        remainder,
      )
    const sectionEnd = nextHeading ? end + nextHeading.index : content.length
    return {
      sectionKey: '',
      headingRange: { start, end },
      sectionRange: { start, end: sectionEnd },
    }
  }

  return { sectionKey: '', headingRange: null, sectionRange: null }
}
