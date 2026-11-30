import type {
  DischargePrescriptionGroup,
  DischargePrescriptionItem,
  EditableMedicalRecordDocument,
} from './types'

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

function drugNamesMatch(target: string, candidate?: string): boolean {
  const normalizedTarget = normalizeDrugIdentity(target)
  const normalizedCandidate = normalizeDrugIdentity(candidate)
  if (!normalizedTarget || !normalizedCandidate) return false
  if (normalizedTarget === normalizedCandidate) return true
  const strippedTarget = stripDrugBrackets(target)
  const strippedCandidate = stripDrugBrackets(candidate)
  return Boolean(strippedTarget && strippedCandidate && strippedTarget === strippedCandidate)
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

  const matches: Array<{ group: DischargePrescriptionGroup; item: DischargePrescriptionItem }> = []
  for (const group of prescriptions) {
    for (const item of group.items) {
      const candidates = [item.drug_name, item.generic_name, item.brand_name]
      if (cleanTargets.some((target) => candidates.some((candidate) => drugNamesMatch(target, candidate)))) {
        matches.push({ group, item })
      }
    }
  }

  if (matches.length === 1 && cleanTargets.length === 1) {
    const only = matches[0]
    return {
      mode: 'unique',
      focusedItemKey: only.item.item_key,
      matchedItemKeys: [only.item.item_key],
      candidateItems: [
        {
          itemKey: only.item.item_key,
          prescriptionId: only.group.prescription_id,
          drugName: only.item.drug_name || '未提供',
          specification: only.item.specification || '未提供',
          singleDoseDisplay: only.item.single_dose_display || '未提供',
          route: only.item.route || '未提供',
          frequency: only.item.frequency || '未提供',
        },
      ],
      reasonText: `已定位到「${only.item.drug_name || cleanTargets[0]}」所在处方明细，下方保留完整药单。`,
    }
  }

  if (matches.length >= 2) {
    return {
      mode: 'candidates',
      focusedItemKey: '',
      matchedItemKeys: matches.map(({ item }) => item.item_key),
      candidateItems: matches.map(({ group, item }) => ({
        itemKey: item.item_key,
        prescriptionId: group.prescription_id,
        drugName: item.drug_name || '未提供',
        specification: item.specification || '未提供',
        singleDoseDisplay: item.single_dose_display || '未提供',
        route: item.route || '未提供',
        frequency: item.frequency || '未提供',
      })),
      reasonText: `匹配到 ${matches.length} 条候选处方明细（存在同名多条或多项结果），未自动选定首条，请选择候选项核对。`,
    }
  }

  return {
    mode: 'none',
    focusedItemKey: '',
    matchedItemKeys: [],
    candidateItems: [],
    reasonText: '未在有效出院带药处方中唯一匹配到指定药品，已展示完整处方药单供核对。',
  }
}

export function findDischargeOrderSectionLocation(document: EditableMedicalRecordDocument): {
  sectionKey: string
  headingRange: { start: number; end: number } | null
} {
  const sections = document.sections || []
  const byField = sections.find((section) => {
    const key = normalizeDrugIdentity(section.key)
    const field = normalizeDrugIdentity(section.source_field)
    return (
      key === 'discharge_order' ||
      key === 'discharge_medications' ||
      field === 'discharge_order' ||
      field === 'discharge_medications'
    )
  })
  if (byField) {
    return { sectionKey: byField.key, headingRange: null }
  }

  const byLabel = sections.find((section) =>
    /出院医嘱|出院带药|用药指导/u.test(String(section.label || '')),
  )
  if (byLabel) {
    return { sectionKey: byLabel.key, headingRange: null }
  }

  const content = String(document.content || '')
  const match = /(?:^|\n)([ \t]*(?:[一二三四五六七八九十\d]+[、.．]\s*)?(?:出院医嘱|出院带药|用药指导)[^\n]{0,20})/u.exec(
    content,
  )
  if (match && match[1]) {
    const start = match.index + (match[0].startsWith('\n') ? 1 : 0)
    const end = start + match[1].length
    return { sectionKey: '', headingRange: { start, end } }
  }

  return { sectionKey: '', headingRange: null }
}
