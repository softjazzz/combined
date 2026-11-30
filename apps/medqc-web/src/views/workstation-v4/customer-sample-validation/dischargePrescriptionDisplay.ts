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
  /(\d+(?:\.\d+)?)\s*(mg|g|ug|μg|µg|ml|l|iu|万u|u|单位|%)/giu
const COUNT_TOKEN_RE = /(\d+(?:\.\d+)?)\s*(丸|片|粒|袋|支|滴|喷|贴)/giu

function normalizeNumericUnitToken(numberRaw: string, unitRaw: string): string {
  const numeric = Number(numberRaw)
  const normalizedNum = Number.isFinite(numeric) ? String(numeric) : numberRaw
  const unit = unitRaw.normalize('NFKC').toLowerCase().replace('µ', 'μ')
  return `${normalizedNum}${unit}`
}

type SplitSpecTokens = {
  strength: Set<string>
  count: Set<string>
}

function extractSplitSpecTokens(text?: string): SplitSpecTokens {
  const normalized = String(text || '').normalize('NFKC')
  const strength = new Set<string>()
  const count = new Set<string>()
  if (!normalized) return { strength, count }
  for (const match of normalized.matchAll(STRENGTH_TOKEN_RE)) {
    const token = normalizeNumericUnitToken(match[1] || '', match[2] || '')
    if (token) strength.add(token)
  }
  for (const match of normalized.matchAll(COUNT_TOKEN_RE)) {
    const token = normalizeNumericUnitToken(match[1] || '', match[2] || '')
    if (token) count.add(token)
  }
  return { strength, count }
}

function extractBracketedSplitSpecTokens(value?: string): SplitSpecTokens {
  const raw = String(value || '')
  const bracketMatches = raw.match(/[（(][^）)]*[）)]/gu) || []
  const strength = new Set<string>()
  const count = new Set<string>()
  for (const segment of bracketMatches) {
    const split = extractSplitSpecTokens(segment)
    split.strength.forEach((token) => strength.add(token))
    split.count.forEach((token) => count.add(token))
  }
  return { strength, count }
}

function isSubset(required: Set<string>, actual: Set<string>): boolean {
  for (const token of required) {
    if (!actual.has(token)) return false
  }
  return true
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

  const targetTokens = extractBracketedSplitSpecTokens(target)
  if (targetTokens.strength.size === 0 && targetTokens.count.size === 0) {
    return 'exact'
  }

  // 按“含量”和“包装数量”逐字段比较（严禁合并 generic_name / brand_name 掩盖字段间矛盾）：
  // 1) 结构化规格列明确与目标矛盾，或全部带该维度的名称字段均与目标矛盾 -> 排除（'none'）；
  // 2) 不同名称字段在同一维度互相矛盾（如通用名 40mg、商品名 80mg）-> 保留人工候选（'ambiguous'），取消自动高亮；
  // 3) 各字段互补且无矛盾、共同满足目标全部维度 -> 唯一命中（'exact'）；缺维度时保留人工候选。
  const structuredTokens = extractSplitSpecTokens(item.specification)
  const uniqueNameCandidates = Array.from(new Set(nameCandidates.map((name) => name.trim())))
  const perNameTokens = uniqueNameCandidates.map((candidate) => extractSplitSpecTokens(candidate))

  let hasInternalFieldConflict = false

  const evaluateDimension = (
    targetSet: Set<string>,
    structuredSet: Set<string>,
    nameSets: Set<string>[],
  ): 'none' | 'conflict_candidate' | 'ok' => {
    if (targetSet.size === 0) return 'ok'
    if (structuredSet.size > 0 && !isSubset(targetSet, structuredSet)) {
      return 'none'
    }
    const nonEmptyNameSets = nameSets.filter((set) => set.size > 0)
    if (nonEmptyNameSets.length > 0) {
      let matched = 0
      let conflicted = 0
      for (const set of nonEmptyNameSets) {
        if (isSubset(targetSet, set)) matched += 1
        else conflicted += 1
      }
      if (conflicted > 0) {
        return matched > 0 || (structuredSet.size > 0 && isSubset(targetSet, structuredSet))
          ? 'conflict_candidate'
          : 'none'
      }
    }
    return 'ok'
  }

  const strengthCheck = evaluateDimension(
    targetTokens.strength,
    structuredTokens.strength,
    perNameTokens.map((tokens) => tokens.strength),
  )
  if (strengthCheck === 'none') return 'none'
  if (strengthCheck === 'conflict_candidate') hasInternalFieldConflict = true

  const countCheck = evaluateDimension(
    targetTokens.count,
    structuredTokens.count,
    perNameTokens.map((tokens) => tokens.count),
  )
  if (countCheck === 'none') return 'none'
  if (countCheck === 'conflict_candidate') hasInternalFieldConflict = true

  if (hasInternalFieldConflict) {
    return 'ambiguous'
  }

  const combinedStrength = new Set<string>(structuredTokens.strength)
  const combinedCount = new Set<string>(structuredTokens.count)
  for (const tokens of perNameTokens) {
    tokens.strength.forEach((token) => combinedStrength.add(token))
    tokens.count.forEach((token) => combinedCount.add(token))
  }

  const strengthSatisfied =
    targetTokens.strength.size === 0 || isSubset(targetTokens.strength, combinedStrength)
  const countSatisfied =
    targetTokens.count.size === 0 || isSubset(targetTokens.count, combinedCount)

  return strengthSatisfied && countSatisfied ? 'exact' : 'ambiguous'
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
          ? '目标药品存在规格未标注或字段规格不一致，未自动高亮，请核对下方候选项。'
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
