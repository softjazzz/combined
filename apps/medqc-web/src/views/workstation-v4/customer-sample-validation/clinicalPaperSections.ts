/**
 * 临床白纸式病历阅读器 — 连续无换行（LF=0）正文结构化分节映射工具
 *
 * 设计约束：
 * 1. 仅负责只读展示映射，不参与任何质控判定逻辑，绝不改写或截断原始正文；
 * 2. 严格维护原文连续无重叠无遗漏分区：
 *    slices.map(s => s.rawLeading + s.rawHeading + s.rawSeparator + s.text).join('') === rawText；
 * 3. 明确区分原文标题（rawHeading）、实际分隔符（rawSeparator）、正文（text）与推断生成的展示标题，
 *    绝不高亮原文中不存在的推断标题或补造文本；
 * 4. 保守触发：仅在结构边界识别到至少 2 个规范临床栏目标题时才拆分为结构化分节，
 *    保护编号子项（1./2./3、/4．/（1）等）及引号/括号内正文提及与既往生命体征。
 */

export interface EvidenceTextParts {
  before: string
  match: string
  after: string
}

export interface ClinicalPaperSectionSlice {
  key: string
  /** 规范展示标题（如“主诉”“病例特点”“体格检查”“未归类原文”） */
  label: string
  /** 本片段之前保留的前导原始空白（仅当文首存在纯空白前导时非空） */
  rawLeading: string
  /** 原文中的实际标题文本（推断标题或未归类原文为空字符串，禁止高亮） */
  rawHeading: string
  /** 原文标题与正文之间的实际分隔符（如 “：”“: ”“：:”，无则为空字符串） */
  rawSeparator: string
  /** 整段在原文中的起始偏移（含前导、标题、分隔符、正文） */
  contentStart: number
  /** 整段在原文中的结束偏移（不含） */
  contentEnd: number
  /** 原文标题起始偏移 */
  headingStart: number
  /** 原文标题结束偏移（不含） */
  headingEnd: number
  /** 原文分隔符起始偏移 */
  separatorStart: number
  /** 原文分隔符结束偏移（不含） */
  separatorEnd: number
  /** 原文正文起始偏移 */
  bodyStart: number
  /** 原文正文结束偏移（不含） */
  bodyEnd: number
  /** 原文正文文本，严格等于 rawText.slice(bodyStart, bodyEnd) */
  text: string
  /** 是否为未归类原文保留区 */
  unclassified?: boolean
  /** 是否通过无总标题体格检查生命体征边界推断生成 */
  inferredBoundary?: boolean
}

interface HeadingSpec {
  key: string
  label: string
  /** 允许标题汉字之间存在东华 Caché 常见的内部空白（如“主  诉”“病 例 特 点”“本 病 例 特 点”） */
  pattern: string
}

const CANONICAL_HEADINGS: HeadingSpec[] = [
  // 最长匹配优先：现场首次病程 30/30 使用“本病例特点”
  { key: 'case_characteristic', label: '病例特点', pattern: '本\\s*病\\s*例\\s*特\\s*点' },
  { key: 'case_characteristic', label: '病例特点', pattern: '病\\s*例\\s*特\\s*点' },
  { key: 'chief_complaint', label: '主诉', pattern: '主\\s*诉' },
  { key: 'present_illness', label: '现病史', pattern: '现\\s*病\\s*史' },
  { key: 'past_history', label: '既往史', pattern: '既\\s*往\\s*史' },
  { key: 'personal_history', label: '个人史', pattern: '个\\s*人\\s*史' },
  { key: 'marriage_history', label: '婚育史', pattern: '婚\\s*育\\s*史' },
  { key: 'menstrual_history', label: '月经史', pattern: '月\\s*经\\s*史' },
  { key: 'family_history', label: '家族史', pattern: '家\\s*族\\s*史' },
  { key: 'physical_exam', label: '体格检查', pattern: '体\\s*格\\s*检\\s*查' },
  { key: 'specialist_exam', label: '专科情况', pattern: '专\\s*科\\s*情\\s*况' },
  { key: 'auxiliary_exam', label: '辅助检查', pattern: '辅\\s*助\\s*检\\s*查' },
  { key: 'preliminary_diagnosis', label: '初步诊断', pattern: '初\\s*步\\s*诊\\s*断' },
  { key: 'revised_diagnosis', label: '修正诊断', pattern: '修\\s*正\\s*诊\\s*断' },
  { key: 'confirmed_diagnosis', label: '确定诊断', pattern: '确\\s*定\\s*诊\\s*断' },
  { key: 'tentative_diagnosis', label: '拟诊讨论', pattern: '拟\\s*诊\\s*讨\\s*论' },
  { key: 'diagnosis_basis', label: '诊断依据', pattern: '诊\\s*断\\s*依\\s*据' },
  { key: 'differential_diagnosis', label: '鉴别诊断', pattern: '鉴\\s*别\\s*诊\\s*断' },
  { key: 'treatment_plan', label: '诊疗计划', pattern: '诊\\s*疗\\s*计\\s*划' },
  { key: 'admission_condition', label: '入院情况', pattern: '入\\s*院\\s*情\\s*况' },
  { key: 'admission_diagnosis', label: '入院诊断', pattern: '入\\s*院\\s*诊\\s*断' },
  { key: 'treatment_course', label: '诊疗经过', pattern: '诊\\s*疗\\s*经\\s*过' },
  { key: 'discharge_diagnosis', label: '出院诊断', pattern: '出\\s*院\\s*诊\\s*断' },
  { key: 'discharge_condition', label: '出院情况', pattern: '出\\s*院\\s*情\\s*况' },
  { key: 'discharge_orders', label: '出院医嘱', pattern: '出\\s*院\\s*医\\s*嘱' },
  { key: 'preop_diagnosis', label: '术前诊断', pattern: '术\\s*前\\s*诊\\s*断' },
  { key: 'postop_diagnosis', label: '术后诊断', pattern: '术\\s*后\\s*诊\\s*断' },
  { key: 'planned_operation', label: '拟施手术', pattern: '拟\\s*施\\s*手\\s*术' },
  { key: 'operation_course', label: '手术经过', pattern: '手\\s*术\\s*经\\s*过' },
  { key: 'consultation_purpose', label: '会诊目的', pattern: '会\\s*诊\\s*目\\s*的' },
  { key: 'consultation_opinion', label: '会诊意见', pattern: '会\\s*诊\\s*意\\s*见' },
  { key: 'rescue_course', label: '抢救经过', pattern: '抢\\s*救\\s*经\\s*过' },
  { key: 'death_cause', label: '死亡原因', pattern: '死\\s*亡\\s*原\\s*因' },
]

const HEADING_LOOKUP = new Map<string, HeadingSpec>([
  ['本病例特点', CANONICAL_HEADINGS[0]!],
  ...CANONICAL_HEADINGS.slice(1).map((h): [string, HeadingSpec] => [h.label, h]),
])

const COMBINED_HEADING_REGEX = new RegExp(
  `(${CANONICAL_HEADINGS.map((h) => h.pattern).join('|')})([ \\t]*[：:]+[ \\t]*)`,
  'gu',
)

const UNLABELED_VITALS_REGEX =
  /(?:^|[\s。；;！？!?])(T\s*[：:]?\s*\d{2}(?:\.\d)?\s*[℃°C]\s*[,，、\s]+P\s*[：:]?\s*\d{2,3})/gu

const NUMBERED_SUBITEM_PREFIX_REGEX =
  /(?:^|[\s。；;：:，,])(?:[（(]\s*\d{1,2}\s*[）)]|\d{1,2}\s*[.、．)）]|[①②③④⑤⑥⑦⑧⑨⑩])\s*(?:[\u4e00-\u9fa5]{1,4})?$/u

/** 引号/括号嵌套检查：支持中英文括号、中英文引号、方括号及多层嵌套 */
function isInsideQuotesOrBrackets(text: string, index: number): boolean {
  let cnQuoteDepth = 0
  let cnSingleQuoteDepth = 0
  let parenDepth = 0
  let bracketDepth = 0
  let asciiDoubleQuotes = 0
  for (let i = 0; i < index; i += 1) {
    const ch = text[i]
    if (ch === '“') cnQuoteDepth += 1
    else if (ch === '”' && cnQuoteDepth > 0) cnQuoteDepth -= 1
    else if (ch === '‘') cnSingleQuoteDepth += 1
    else if (ch === '’' && cnSingleQuoteDepth > 0) cnSingleQuoteDepth -= 1
    else if (ch === '（' || ch === '(') parenDepth += 1
    else if ((ch === '）' || ch === ')') && parenDepth > 0) parenDepth -= 1
    else if (ch === '【' || ch === '[') bracketDepth += 1
    else if ((ch === '】' || ch === ']') && bracketDepth > 0) bracketDepth -= 1
    else if (ch === '"') asciiDoubleQuotes += 1
  }
  return (
    cnQuoteDepth > 0 ||
    cnSingleQuoteDepth > 0 ||
    parenDepth > 0 ||
    bracketDepth > 0 ||
    asciiDoubleQuotes % 2 === 1
  )
}

/** 编号子项保护：覆盖 1. / 1.无空格 / 2. / 3、 / 4．院内 / （1） 以及紧接冒号或前一子项 */
function isPrecededByNumberedSubItem(text: string, index: number): boolean {
  const prefix = text.slice(Math.max(0, index - 20), index)
  return NUMBERED_SUBITEM_PREFIX_REGEX.test(prefix)
}

/** 结构边界判定：文首、换行、空白或句末标点之后才允许作为顶层栏目起点 */
function isAtStructuralBoundary(text: string, index: number): boolean {
  if (index === 0) return true
  const prev = text[index - 1] || ''
  return /[\r\n\s。；;！？!?\]]/u.test(prev)
}

/**
 * 识别东华 Caché 入院记录中常见“无总标题的体格检查段”（紧接在既往史/个人史/婚育史/家族史后，
 * 位于独立句界且不在引号或括号内，直接以生命体征 `T ... P ...` 开头）。
 */
function findUnlabeledPhysicalExamOffset(
  text: string,
  start: number,
  end: number,
): number {
  const slice = text.slice(start, end)
  UNLABELED_VITALS_REGEX.lastIndex = 0
  let match: RegExpExecArray | null
  while ((match = UNLABELED_VITALS_REGEX.exec(slice)) !== null) {
    const token = match[1] || ''
    const leadLen = match[0].length - token.length
    const absIdx = start + match.index + leadLen

    // 1. 绝不拆分位于中英文括号或引号内部的生命体征（如“（曾测 T 38℃ P 80）”）
    if (isInsideQuotesOrBrackets(text, absIdx)) continue

    // 2. 紧邻的前一个非空白字符必须是句末标点或处于段首（排除“曾测 T 38℃”“院外查 T 38.5℃”等病史叙述引用）
    if (absIdx > start) {
      let prevIdx = absIdx - 1
      while (prevIdx >= start && /[ \t]/u.test(text[prevIdx] || '')) {
        prevIdx -= 1
      }
      if (prevIdx >= start) {
        const prevNonSpace = text[prevIdx] || ''
        if (!/[\r\n。；;！？!?]/u.test(prevNonSpace)) continue
      }
    }

    // 3. 紧接匹配末尾不应立刻出现右括号或右引号（进一步防止误拆括号尾段）
    const afterMatch = text.slice(absIdx + token.length, Math.min(end, absIdx + token.length + 12))
    if (/^\s*(?:次\/分)?\s*[）)》」”"]/u.test(afterMatch)) continue

    return absIdx
  }
  return -1
}

/**
 * 将连续无换行或纯文本临床文书无损映射为结构化分节。
 * 若未识别到至少 2 个可靠临床栏目标题，返回空数组（由调用方保持原样纯文本展示）。
 */
export function parseContinuousClinicalSections(rawText: string): ClinicalPaperSectionSlice[] {
  const text = String(rawText || '')
  if (!text.trim()) return []

  const hits: Array<{
    key: string
    label: string
    rawHeading: string
    rawSeparator: string
    headingStart: number
    headingEnd: number
    separatorStart: number
    separatorEnd: number
    bodyStart: number
  }> = []

  COMBINED_HEADING_REGEX.lastIndex = 0
  let match: RegExpExecArray | null
  while ((match = COMBINED_HEADING_REGEX.exec(text)) !== null) {
    const startIdx = match.index
    const rawHeading = match[1] || ''
    const rawSeparator = match[2] || ''
    const compactHeading = rawHeading.replace(/\s+/gu, '')
    const spec = HEADING_LOOKUP.get(compactHeading)
    if (!spec) continue
    if (!isAtStructuralBoundary(text, startIdx)) continue
    if (isInsideQuotesOrBrackets(text, startIdx)) continue
    if (isPrecededByNumberedSubItem(text, startIdx)) continue

    const headingEnd = startIdx + rawHeading.length
    const separatorEnd = headingEnd + rawSeparator.length
    hits.push({
      key: spec.key,
      label: spec.label,
      rawHeading,
      rawSeparator,
      headingStart: startIdx,
      headingEnd,
      separatorStart: headingEnd,
      separatorEnd,
      bodyStart: separatorEnd,
    })
  }

  if (hits.length < 2) return []

  const slices: ClinicalPaperSectionSlice[] = []
  const keyCounter = new Map<string, number>()
  const nextUniqueKey = (base: string) => {
    const count = (keyCounter.get(base) || 0) + 1
    keyCounter.set(base, count)
    return count === 1 ? base : `${base}_${count}`
  }

  // 1. 首栏之前存在非空白内容时作为“未归类原文”保留；若仅为纯空白则归入首栏 rawLeading，保证偏移连续无遗漏
  const firstStart = hits[0]!.headingStart
  let firstLeading = ''
  let firstContentStart = firstStart
  if (firstStart > 0) {
    const prefixText = text.slice(0, firstStart)
    if (prefixText.trim()) {
      slices.push({
        key: nextUniqueKey('unclassified_prefix'),
        label: '未归类原文',
        rawLeading: '',
        rawHeading: '',
        rawSeparator: '',
        contentStart: 0,
        contentEnd: firstStart,
        headingStart: 0,
        headingEnd: 0,
        separatorStart: 0,
        separatorEnd: 0,
        bodyStart: 0,
        bodyEnd: firstStart,
        text: prefixText,
        unclassified: true,
      })
    } else {
      firstLeading = prefixText
      firstContentStart = 0
    }
  }

  const hasExplicitPhysicalExam = hits.some((h) => h.key === 'physical_exam')

  for (let i = 0; i < hits.length; i += 1) {
    const current = hits[i]!
    const nextStart = i + 1 < hits.length ? hits[i + 1]!.headingStart : text.length
    const contentStart = i === 0 ? firstContentStart : current.headingStart
    const rawLeading = i === 0 ? firstLeading : ''

    if (
      !hasExplicitPhysicalExam &&
      ['past_history', 'personal_history', 'marriage_history', 'menstrual_history', 'family_history'].includes(
        current.key,
      )
    ) {
      const vitalsOffset = findUnlabeledPhysicalExamOffset(text, current.bodyStart, nextStart)
      if (vitalsOffset > current.bodyStart) {
        slices.push({
          key: nextUniqueKey(current.key),
          label: current.label,
          rawLeading,
          rawHeading: current.rawHeading,
          rawSeparator: current.rawSeparator,
          contentStart,
          contentEnd: vitalsOffset,
          headingStart: current.headingStart,
          headingEnd: current.headingEnd,
          separatorStart: current.separatorStart,
          separatorEnd: current.separatorEnd,
          bodyStart: current.bodyStart,
          bodyEnd: vitalsOffset,
          text: text.slice(current.bodyStart, vitalsOffset),
        })
        slices.push({
          key: nextUniqueKey('physical_exam'),
          label: '体格检查',
          rawLeading: '',
          rawHeading: '',
          rawSeparator: '',
          contentStart: vitalsOffset,
          contentEnd: nextStart,
          headingStart: vitalsOffset,
          headingEnd: vitalsOffset,
          separatorStart: vitalsOffset,
          separatorEnd: vitalsOffset,
          bodyStart: vitalsOffset,
          bodyEnd: nextStart,
          text: text.slice(vitalsOffset, nextStart),
          inferredBoundary: true,
        })
        continue
      }
    }

    slices.push({
      key: nextUniqueKey(current.key),
      label: current.label,
      rawLeading,
      rawHeading: current.rawHeading,
      rawSeparator: current.rawSeparator,
      contentStart,
      contentEnd: nextStart,
      headingStart: current.headingStart,
      headingEnd: current.headingEnd,
      separatorStart: current.separatorStart,
      separatorEnd: current.separatorEnd,
      bodyStart: current.bodyStart,
      bodyEnd: nextStart,
      text: text.slice(current.bodyStart, nextStart),
    })
  }

  return slices
}

/**
 * 按原始偏移无损还原全文，用于断言分区连续、无重叠、无遗漏。
 */
export function reconstructRawFromClinicalSlices(slices: ClinicalPaperSectionSlice[]): string {
  return slices
    .map((slice) => `${slice.rawLeading}${slice.rawHeading}${slice.rawSeparator}${slice.text}`)
    .join('')
}

/**
 * 校验分区偏移是否严格满足连续、无重叠、完整覆盖 [0, rawText.length)。
 */
export function verifyClinicalSlicesLossless(
  rawText: string,
  slices: ClinicalPaperSectionSlice[],
): boolean {
  if (!slices.length) return true
  if (slices[0]!.contentStart !== 0) return false
  for (let i = 0; i < slices.length; i += 1) {
    const s = slices[i]!
    if (s.contentStart > s.headingStart || s.headingStart > s.headingEnd) return false
    if (s.headingEnd !== s.separatorStart || s.separatorStart > s.separatorEnd) return false
    if (s.separatorEnd !== s.bodyStart || s.bodyStart > s.bodyEnd || s.bodyEnd !== s.contentEnd) {
      return false
    }
    if (rawText.slice(s.contentStart, s.headingStart) !== s.rawLeading) return false
    if (rawText.slice(s.headingStart, s.headingEnd) !== s.rawHeading) return false
    if (rawText.slice(s.separatorStart, s.separatorEnd) !== s.rawSeparator) return false
    if (rawText.slice(s.bodyStart, s.bodyEnd) !== s.text) return false
    if (i > 0 && slices[i - 1]!.contentEnd !== s.contentStart) return false
  }
  if (slices[slices.length - 1]!.contentEnd !== rawText.length) return false
  return reconstructRawFromClinicalSlices(slices) === rawText
}

/**
 * 统计原始文本的换行与制表符特征，用于“原始内容”只读模式元信息展示。
 */
export function inspectRawTextLayoutMetrics(rawText: string): {
  totalChars: number
  lfCount: number
  crCount: number
  tabCount: number
  isSingleLine: boolean
} {
  const text = String(rawText || '')
  const lfCount = (text.match(/\n/gu) || []).length
  const crCount = (text.match(/\r/gu) || []).length
  const tabCount = (text.match(/\t/gu) || []).length
  return {
    totalChars: text.length,
    lfCount,
    crCount,
    tabCount,
    isSingleLine: text.length > 0 && lfCount === 0 && crCount === 0,
  }
}

/**
 * 将全局证据区间 [range.start, range.end) 精准切分到单个原文片段 [sliceStart, sliceEnd) 中。
 */
export function sliceTextWithEvidenceRange(
  text: string,
  sliceStart: number,
  sliceEnd: number,
  range: { start: number; end: number } | null,
): EvidenceTextParts {
  if (!text || !range || range.end <= sliceStart || range.start >= sliceEnd) {
    return { before: text, match: '', after: '' }
  }
  const localStart = Math.max(0, range.start - sliceStart)
  const localEnd = Math.min(text.length, range.end - sliceStart)
  if (localEnd <= localStart) {
    return { before: text, match: '', after: '' }
  }
  return {
    before: text.slice(0, localStart),
    match: text.slice(localStart, localEnd),
    after: text.slice(localEnd),
  }
}

/**
 * 对单个分节的原文标题、分隔符与正文三部分分别计算精确证据高亮切分。
 * 对于推断生成的展示标题（rawHeading === ''），headingParts.match 恒为空，绝不高亮伪造标题。
 */
export function buildSectionEvidenceHighlights(
  slice: ClinicalPaperSectionSlice,
  baseOffset: number,
  range: { start: number; end: number } | null,
): {
  headingParts: EvidenceTextParts
  separatorParts: EvidenceTextParts
  bodyParts: EvidenceTextParts
  hasAnyMatch: boolean
  matchedText: string
} {
  const headingParts = slice.rawHeading
    ? sliceTextWithEvidenceRange(
        slice.rawHeading,
        baseOffset + slice.headingStart,
        baseOffset + slice.headingEnd,
        range,
      )
    : { before: '', match: '', after: '' }

  const separatorParts = slice.rawSeparator
    ? sliceTextWithEvidenceRange(
        slice.rawSeparator,
        baseOffset + slice.separatorStart,
        baseOffset + slice.separatorEnd,
        range,
      )
    : { before: '', match: '', after: '' }

  const bodyParts = sliceTextWithEvidenceRange(
    slice.text,
    baseOffset + slice.bodyStart,
    baseOffset + slice.bodyEnd,
    range,
  )

  const matchedText = `${headingParts.match}${separatorParts.match}${bodyParts.match}`
  return {
    headingParts,
    separatorParts,
    bodyParts,
    hasAnyMatch: matchedText.length > 0,
    matchedText,
  }
}
